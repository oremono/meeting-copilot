"""Director: turns transcript finals into dispatcher actions, with Jev as the gate.

Speaker finals are gated (one Jev call each, serialised so order holds);
user finals only enter the transcript. Each call gets a context packet
rebuilt from scratch: transcript window, open cards, in-flight answer, screen.
Without a gate, or when Jev fails or is unsure, the dispatcher's heuristics run.
"""

import asyncio
import io
import math
import re
import time
import traceback
from collections.abc import Callable
from dataclasses import dataclass

from .cards import Card, CodeBlock
from .jev_gate import JevGate, Thresholds, Verdict, decide
from .screen_context import ScreenWatcher
from .session_log import log_event
from .transcript import Transcript

HOLD_SECONDS = 2.5
HOLD_CAP_SECONDS = 8.0  # a hold chain this old (from its first fragment) is flushed once the speaker is quiet
HOLD_HARD_CAP_SECONDS = 20.0  # ... and whatever they are doing at this age: a hold can't live forever
PHASE_MIN_GAP = 30.0  # an automatic phase change this soon after the last one is the same announcement continuing
INCOMPLETE_COMPLETE = 0.2  # a capped hold whose verdict is incomplete and this unfinished may be SKIPped
SCREEN_FRESH_SECONDS = 1.5  # an older snapshot gets a fresh frame (no OCR) for a card that needs the screen
SCREEN_MAX_SIDE = 1568  # long side of an attached screenshot; larger images are scaled down anyway
COMBINE_MAX_AGE = 8.0  # older in-flight answers (or ones already showing code) get a follow-up, not a restart
BACKCHANNEL_WORDS = 2  # "yeah", "mm-hm okay": the user acknowledging, not taking the turn
SCREEN_WORDS = re.compile(r"\b(this|these|here|code|screen|line|function|output|error|bug)\b", re.I)


@dataclass(frozen=True)
class Decision:
    text: str
    action: str
    card_id: int | None
    verdict: Verdict | None
    screen_attached: bool
    utts: tuple[str, ...] = ()   # heard-line ids this decision covers (held fragments merge several)
    new_card: int | None = None  # the card it asked for; links to the ask/first_token/answer events


def card_row(card: Card, pinned_id: int | None) -> dict:
    return {"id": card.id, "title": card.label[:80], "question": card.question[:200], "state": card.state,
            "summary": card.first_line()[:160],
            "has_code": any(isinstance(b, CodeBlock) for s in card.sections for b in s.blocks),
            "pinned": card.id == pinned_id}


def png(img) -> bytes:
    if max(img.size) > SCREEN_MAX_SIDE:  # copy: the snapshot image is shared
        img = img.copy()
        img.thumbnail((SCREEN_MAX_SIDE, SCREEN_MAX_SIDE))
    buf = io.BytesIO()
    img.save(buf, format="PNG", optimize=False)  # optimize=True cost 0.2-0.3 s on the question's path
    return buf.getvalue()


class Director:
    def __init__(self, dispatcher, gate: JevGate | None, transcript: Transcript, *,
                 screen: ScreenWatcher | None = None, meeting: dict | None = None,
                 pinned: Callable[[], int | None] = lambda: None,
                 on_decision: Callable[[Decision], None] | None = None,
                 thresholds: Thresholds = Thresholds(), clock: Callable[[], float] = time.monotonic,
                 timers: bool = True, state=None, recycle: Callable[[], None] | None = None) -> None:
        self.dispatcher = dispatcher
        self.gate = gate
        self.transcript = transcript
        self.screen = screen
        self.meeting = meeting if meeting is not None else {}
        self.state = state          # StateKeeper: its memo and turns go at a phase change
        self._recycle = recycle     # () -> None: start fresh claude processes (their history is the old phase)
        self._base_round = self.meeting.get("round")  # the --round flag; a manual clear returns to it
        self._last_phase = -math.inf  # when the last phase change happened
        self.pinned = pinned
        self.on_decision = on_decision
        self.thresholds = thresholds
        self._clock = clock
        self._timers = timers
        self._lock = asyncio.Lock()
        self._held: tuple[float, str, Verdict | None] | None = None
        self._held_utts: list[str] = []  # heard-line ids folded into the held fragment
        self._held_parts: list = []  # transcript utterances folded into the held fragment
        self._held_first = 0.0  # when the hold chain's first fragment was held (HOLD_CAP_SECONDS)
        self._last_activity = 0.0  # speaker still talking (interim transcripts) keeps a hold open
        self._user_turns = 0  # user finals past the backchannel size; a gate call compares it
        self._tasks: set[asyncio.Task] = set()
        self.decisions: list[Decision] = []

    def speaker_active(self, at: float | None = None) -> None:
        """Interim transcript seen: the speaker is mid-turn, so a held fragment isn't stale yet."""
        self._last_activity = self._clock() if at is None else at

    def _hold_stale(self) -> bool:
        return bool(self._held) and self._clock() - max(self._held[0], self._last_activity) > HOLD_SECONDS

    def _chain_capped(self, first: float) -> bool:
        """A hold chain started at `first` is too old: past the soft cap once the speaker is quiet, or past
        the hard cap regardless. The old 8 s cap fired mid-sentence (the real question came 11 s later)."""
        age = self._clock() - first
        quiet = self._clock() - self._last_activity > HOLD_SECONDS
        return age >= HOLD_HARD_CAP_SECONDS or (age >= HOLD_CAP_SECONDS and quiet)

    def _hold_capped(self) -> bool:
        return bool(self._held) and self._chain_capped(self._held_first)

    def _spawn(self, coro) -> None:
        """Fire-and-forget with a reference kept and errors logged (they used to vanish)."""
        task = asyncio.ensure_future(coro)
        self._tasks.add(task)
        task.add_done_callback(self._task_done)

    def _task_done(self, task: asyncio.Task) -> None:
        self._tasks.discard(task)
        if task.cancelled() or task.exception() is None:
            return
        exc = task.exception()
        log_event("task_error", where="director", error=f"{type(exc).__name__}: {exc}"[:300],
                  traceback="".join(traceback.format_exception(type(exc), exc, exc.__traceback__)))

    def user_said(self, text: str) -> None:
        """Sync callback for live STT; the user speaking ends the speaker's turn. A one- or
        two-word backchannel ("yeah", "mm-hm", or speaker bleed) doesn't: it used to flush a
        half-heard question early."""
        self.transcript.add("user", text)
        log_event("heard", speaker="user", text=text)
        if len(text.split()) > BACKCHANNEL_WORDS:
            self._user_turns += 1  # also seen by a gate call in flight, whose hold isn't set yet
            if self._held:
                self._spawn(self._flush_this(self._held))

    async def user_spoke(self, text: str) -> None:
        """Awaitable variant (replays, tests)."""
        self.transcript.add("user", text)
        await self.flush_held()

    async def speaker_said(self, text: str, uid: str | None = None) -> Decision:
        at = self._clock()  # arrival time: a line that waits on the lock still sorts where it was spoken
        async with self._lock:
            if self._hold_stale():
                await self._flush()
            return await self._handle(text, uid, at)

    async def flush_held(self) -> None:
        async with self._lock:
            await self._flush()

    async def _flush_this(self, held, capped: bool = False) -> None:
        """Flush `held` only if it is still the hold: a newer one (merged meanwhile) keeps its own window."""
        async with self._lock:
            if self._held is held:
                await self._flush(capped)

    async def flush_if_stale(self) -> None:
        async with self._lock:
            if self._hold_stale():
                await self._flush()

    async def _flush(self, capped: bool = False) -> None:
        """Nothing completed the held fragment: decide on it as it stands.

        Anything held has a question mass under the answer threshold, so an unclear fragment
        falls back to the heuristics (the answer model can still SKIP it): a missed question
        costs more than an extra card. Only clear non-questions are dropped.
        """
        if not self._held:
            return
        held, parts, first = self._held, self._held_parts, self._held_first
        _, text, verdict = held
        self._held = None
        utts, self._held_utts, self._held_parts = tuple(self._held_utts), [], []
        inflight = self.dispatcher.inflight
        action, card_id = self._decide(verdict, inflight, text, allow_hold=False)
        try:
            await self._act(action, card_id, text, verdict, flushed=True, utts=utts, carried=len(utts),
                            capped=capped)
        except BaseException:
            self._restore(held, list(utts), parts, first)  # keep the fragment for the next final
            if self._timers and self._held is held:  # the fired timer is gone: without a new one a
                asyncio.get_running_loop().call_later(HOLD_SECONDS + 0.1, self._expire_hold, held[0])
            raise

    def _restore(self, held, utts: list[str], parts: list, first: float) -> None:
        """A failed decision puts its text back on hold instead of losing it (unless a newer hold exists)."""
        if self._held is None:
            self._held, self._held_utts, self._held_parts, self._held_first = held, utts, parts, first

    def _decide(self, verdict: Verdict | None, inflight, text: str, allow_hold: bool = True) -> tuple[str, int | None]:
        """decide() plus the user's-questions phase: only a clear question gets a card there (the
        closing "any questions? / thanks / bye" storm was 11 asks, all SKIP). With the gate down
        (verdict None) the heuristics must not defeat the mute."""
        if self.meeting.get("round") == "qa" and (verdict is None
                                                  or verdict.question_mass < self.thresholds.qa_question):
            return "ignore", None
        return decide(verdict, inflight[0].id if inflight else None, self.thresholds, allow_hold=allow_hold,
                      text=text)

    def _phase_due(self, verdict: Verdict) -> bool:
        """A new round needs `phase`; the user's questions need `qa_phase` (it mutes cards) and are entered
        once ("thank you, bye" scored qa 0.99 again four minutes into them)."""
        if verdict.phase == "qa":
            return verdict.phase_p >= self.thresholds.qa_phase and self.meeting.get("round") != "qa"
        return verdict.phase_p >= self.thresholds.phase

    def _phase_gap_ok(self, now: float) -> bool:
        if now - self._last_phase >= PHASE_MIN_GAP:
            return True
        log_event("phase_skipped", reason="too soon after the last phase change",
                  since_s=round(now - self._last_phase, 1))
        return False

    async def new_phase(self, label: str, cause: str) -> dict:
        """The meeting moved on (a new round or task, the user's questions, or the user pressed clear):
        drop the cards, the memo (facts stay), the conversation and any held fragment, so nothing from the old
        phase is routed into or written against the new one. Label "manual" restores the --round flag."""
        async with self._lock:
            return await self._new_phase(label, cause)

    async def _new_phase(self, label: str, cause: str, keep: tuple = (), keep_text: str | None = None) -> dict:
        """`keep`/`keep_text`: the speaker line (and held fragments) that announced the phase; it belongs to it."""
        self._last_phase = self._clock()
        dropped = {"cards": len(self.dispatcher.cards), "held": bool(self._held)}
        self._held, self._held_utts, self._held_parts, self._held_first = None, [], [], 0.0
        await self.dispatcher.clear()
        dropped["transcript_lines"] = self.transcript.clear(keep)
        if self.state is not None:
            dropped["memo"] = self.state.reset_phase(keep_text)
        if label == "manual":
            if self._base_round is None:
                self.meeting.pop("round", None)
            else:
                self.meeting["round"] = self._base_round
        else:
            self.meeting["round"] = label
        # nothing to forget (the first line of the meeting): leave the warm processes alone
        had_history = bool(dropped["cards"] or dropped["transcript_lines"]
                           or dropped.get("memo", {}).get("stage") not in (None, "other"))
        if self._recycle is not None and had_history:  # fresh claude processes: the old conversation goes too
            try:
                self._recycle()
            except Exception as exc:
                log_event("task_error", where="recycle", error=f"{type(exc).__name__}: {exc}"[:300])
        log_event("phase_change", label=label, cause=cause, dropped=dropped, recycled=had_history)
        return dropped

    def packet(self, latest: str, utterance=None, held: tuple = ()) -> dict:
        """`held`: earlier fragments already merged into `latest`, so they aren't repeated in `recent`."""
        inflight = self.dispatcher.inflight
        pinned = self.pinned()
        recent = self.transcript.recent(exclude=utterance)
        for u in reversed(held):
            i = next((i for i in range(len(recent) - 1, -1, -1)
                      if recent[i]["speaker"] == u.speaker and recent[i]["text"] == u.text), None)
            if i is not None:
                del recent[i]
        return {
            "transcript": {"latest": latest,
                           "seconds_since_previous": self.transcript.seconds_since_last(
                               "speaker", held[0] if held else utterance),
                           "recent": recent},
            "cards": [card_row(c, pinned) for c in self.dispatcher.cards[-12:]],
            "inflight": {"card_id": inflight[0].id, "seconds_streaming": round(inflight[1], 1)} if inflight else None,
            "screen": self.screen.snapshot.packet() if self.screen else {},
            "meeting": self.meeting,
        }

    async def _handle(self, text: str, uid: str | None = None, at: float | None = None) -> Decision:
        utterance = self.transcript.add("speaker", text, at=at)
        now = self._clock()
        first = self._held_first if self._held else now  # start of the hold chain
        if self._held:
            text = f"{self._held[1]} {text}"
        self._held = None
        held_parts, self._held_parts = tuple(self._held_parts), []
        carried = len(self._held_utts)  # these ids were already logged on the earlier hold row
        utts = (*self._held_utts, *([uid] if uid else []))
        self._held_utts = []
        user_turns = self._user_turns
        verdict = None
        try:
            if self.gate is None:
                card = await self.dispatcher.ask(text)
                return self._record(Decision(text, "fallback", None, None, False, utts, getattr(card, "id", None)),
                                    carried)

            verdict = await self.gate.evaluate(self.packet(text, utterance, held_parts))
            if verdict and self._phase_due(verdict) and self._phase_gap_ok(now):
                # a new round: the old cards, memo and conversation go before this line is acted on
                await self._new_phase("qa" if verdict.phase == "qa" else "new_round",
                                      f"jev phase_change {verdict.phase_p:.2f}",
                                      keep=(*held_parts, utterance), keep_text=text)
            inflight = self.dispatcher.inflight
            action, card_id = self._decide(verdict, inflight, text)
            chain_capped = self._chain_capped(first)
            user_took_turn = self._user_turns != user_turns
            if action == "hold" and (user_took_turn or chain_capped):
                # the user took the turn during the gate call, or the chain is too old: decide now
                action, card_id = self._decide(verdict, inflight, text, allow_hold=False)
                return await self._act(action, card_id, text, verdict, flushed=True, utts=utts, carried=carried,
                                       capped=chain_capped and not user_took_turn)
            if action == "hold":
                self._held = (now, text, verdict)
                self._held_utts = list(utts)
                self._held_parts = [*held_parts, utterance]
                self._held_first = first
                if self._timers:
                    asyncio.get_running_loop().call_later(HOLD_SECONDS + 0.1, self._expire_hold, now)
                return self._record(Decision(text, "hold", None, verdict, False, utts), carried)
            return await self._act(action, card_id, text, verdict, utts=utts, carried=carried)
        except BaseException:
            if self._held is None:  # the merged text waits for the next final (or a flush) instead of vanishing
                self._restore((now, text, verdict), list(utts), [*held_parts, utterance], first)
                if self._timers:
                    asyncio.get_running_loop().call_later(HOLD_SECONDS + 0.1, self._expire_hold, now)
            raise

    def _expire_hold(self, held_at: float) -> None:
        if not self._held or self._held[0] != held_at:
            return
        if self._hold_stale():
            self._spawn(self._flush_this(self._held))
        elif self._hold_capped():  # only the hard ceiling gets here while they are still talking
            self._spawn(self._flush_this(self._held, capped=True))
        else:  # still talking: look again once they could have gone quiet
            asyncio.get_running_loop().call_later(HOLD_SECONDS / 2, self._expire_hold, held_at)

    async def _act(self, action: str, card_id: int | None, text: str, verdict: Verdict | None,
                   flushed: bool = False, utts: tuple[str, ...] = (), carried: int = 0,
                   capped: bool = False) -> Decision:
        images: list[bytes] = []
        snapshot = self.screen.snapshot if self.screen else None
        wants_screen = (verdict.needs_screen >= self.thresholds.screen if verdict
                        else action == "fallback" and bool(SCREEN_WORDS.search(text)))  # gate down: guess
        if wants_screen and snapshot and snapshot.image is not None \
                and action in ("new", "followup", "combine", "fallback"):
            image = snapshot.image
            fresh = getattr(self.screen, "fresh_image", None)
            if fresh is not None and self._clock() - snapshot.at > SCREEN_FRESH_SECONDS:
                try:  # the snapshot can be 2.5-5 s old: the card should see the code as it is now
                    fresh_app, fresh_img = await asyncio.wait_for(fresh(), 1.0)
                    if fresh_img is not None and fresh_app == snapshot.app:  # focus moved: keep the snapshot's own frame
                        image = fresh_img
                except Exception as exc:
                    log_event("screen_error", error=f"{type(exc).__name__}: {exc}"[:300])
            try:
                images = [await asyncio.to_thread(png, image)]
            except Exception as exc:  # a bad frame costs the screenshot, not the question
                log_event("screen_error", error=f"{type(exc).__name__}: {exc}"[:300])

        card = next((c for c in self.dispatcher.cards if c.id == card_id), None)
        inflight = self.dispatcher.inflight
        if action == "combine" and card is not None and (
                any(isinstance(b, CodeBlock) for sec in card.sections for b in sec.blocks)
                or (inflight and inflight[0] is card and inflight[1] > COMBINE_MAX_AGE)):
            action = "followup"  # don't wipe an answer the user is already reading
        made = None
        if action == "fallback" and flushed and capped and verdict and verdict.type == "incomplete" \
                and verdict.complete < INCOMPLETE_COMPLETE:
            # cut by the cap, not by the speaker going quiet, and Jev is sure it is a stub: let the card
            # writer SKIP it (a capped stub became card 4, "one Pub/Sub topic per user", before the real question)
            made = await self.dispatcher.ask(text, images)
        elif action == "fallback" and flushed:
            # held fragments the gate never resolved, now the speaker stopped: answer them as a question
            # (a live test lost "how do you maintain max frequency when shrinking" to a card-writer SKIP)
            made = await self.dispatcher.ask_routed(text, images)
        elif action == "fallback":
            made = await self.dispatcher.ask(text, images)
        elif action == "combine" and card is not None:
            made = await self.dispatcher.combine_into(card, text, images)
        elif action == "followup" and card is not None:
            made = await self.dispatcher.ask_routed(text, images, parent=card)
        elif action in ("new", "combine", "followup"):  # its card vanished meanwhile
            made = await self.dispatcher.ask_routed(text, images)
        return self._record(Decision(text, f"flush:{action}" if flushed else action, card_id, verdict,
                                     bool(images), utts, getattr(made, "id", None)), carried)

    def _record(self, decision: Decision, carried: int = 0) -> Decision:
        """`carried`: how many leading `utts` an earlier hold row already logged; a log joiner gives each
        heard id to the last row that lists it (hold rows are provisional)."""
        self.decisions.append(decision)
        v = decision.verdict
        log_event("decision", text=decision.text, action=decision.action, card=decision.card_id,
                  utts=list(decision.utts), carried=carried, new_card=decision.new_card,
                  screen_attached=decision.screen_attached,
                  verdict=None if v is None else {"type": v.type, "type_p": round(v.type_p, 3),
                                                  "complete": round(v.complete, 3), "parent": v.parent,
                                                  "needs_screen": round(v.needs_screen, 3), "mode": v.mode,
                                                  "kind": v.kind, "question_mass": round(v.question_mass, 3)})
        if self.on_decision:
            try:  # a UI hiccup must not undo a decision whose card is already queued
                self.on_decision(decision)
            except Exception as exc:
                log_event("task_error", where="on_decision", error=f"{type(exc).__name__}: {exc}"[:300])
        return decision
