"""State keeper: a running memo of the meeting, so every card is written knowing what is going on.

Cards used to see only the latest question, so they described the screen, gave textbook answers or
asked the user for context they can't give. A small model (Haiku) folds each heard line, and
the screen text when it changes, into a short JSON memo: stage, problem, constraints, approach, the
code's state, what the user already said, open questions. Updates batch: while one is in
flight, new lines queue and go in the next. The card writer reads `context()`.
"""

import asyncio
import hashlib
import json
import re
import time

from .llm.protocol import MessageStop, TextDelta, TurnResult, WorkerError
from .session_log import log_event

STATE_PROMPT = """You keep a running memo of a technical conversation for a concise assistant.
Each message has the current memo (JSON) and new events: lines from the
other speaker (I) and the user (You), transcribed from speech (expect recognition errors), and
sometimes text read from the user's screen (OCR).
Screen text is OCR: l/I, O/0/(), rn/m, a dropped "=" or bracket are read errors, never bugs in the
user's code, so never put them in the memo as syntax errors or bugs. Report a bug only when the
speech says so or the code is wrong under any reading.
Reply with ONLY the updated memo as JSON, no prose:
{"stage": "intro|clarify|approach|coding|testing|complexity|behavioural|system_design|wrap_up|other",
 "seed": "<the one concept being discussed in the recent questions (e.g. why
          maxFreq never needs to decrease; which data may be eventually consistent), at most 20 words.
          Name the topic or question only: never a fix, an answer or a verdict on the user's approach>",
 "rephrased": <true if the other speaker's latest question re-asks or re-explains an earlier one>,
 "problem": "<the problem or question being worked on now, at most 40 words>",
 "constraints": ["<requirements, limits, examples, agreements>"],
 "approach": "<what the user proposed and what was accepted so far, at most 40 words>",
 "code": "<their code: language, what is written, what is missing; empty if none, at most 40 words>",
 "user_said": "<the user's latest points, at most 30 words>",
 "open": ["<questions the other speaker actually asked that are not yet answered; never your own questions,
           guesses or ideas>"],
 "facts": ["<names, numbers and choices that will matter later>"]}
At most 5 items per list. Carry facts forward, drop what is resolved, never invent."""

MEMO_KEYS = ("stage", "seed", "rephrased", "problem", "constraints", "approach", "code", "user_said", "open",
             "facts")
SCREEN_CHARS = 1500
CONTEXT_TURNS = 10  # past turns given to every card
TURN_CHARS = 700    # a long monologue keeps its latest part
BATCH_DELAY = 0.8  # gather a burst of finals into one update
ASK_TIMEOUT = 20.0  # updates take 1-3 s; a hung turn must not freeze the memo for the rest of the meeting
MAX_RETRIES = 2     # a failed batch goes back in the queue this many times, then it is dropped (logged)
MAX_QUEUED = 40     # events kept while updates keep failing

# Re-ask detection at compose time. The memo's `rephrased` lands 2-3 s after the line, after the card was
# written, so a cheap lexical check of the speaker's turn against their earlier turns stands in for it.
STOPWORDS = frozenset("""
a about above after again all also am an and any are around as at back be because been before being
below between both but by can could did do does doing done down each even ever every few for from further
get go going gone got had has have having he her here hers him his how however i if in into is it its
itself just kind know let like ll lot make many may me might more most much must my need no nor not now
of off ok okay on once one only or other our out over own please quite rather re really right said same
say saying see she should so some something sort such sure than that the their them then there these
they thing things think this those though through to too try trying um uh under until up us very want
was way we well were what when where whether which while who whom why will with would yeah yes yet you
your yours
ask asking asked question questions mean meant meaning rephrase repeat once
aap aapne apne apna apni hum humne main mujhe mera meri tum tumne tera teri yeh ye woh wo vo kya kyun kyon
kaise kaisa kab kahan kidhar hai hain ho hoga hogi hoge hota hoti hote tha thi the raha rahe rahi kar karo
karna karte karke kiya kiye ki ka ke ko se mein me par pe aur ya bhi toh to na nahi nahin haan han accha
acha theek thik bas matlab yaar bolo batao samjhe matlab basically actually like ab abhi phir fir
""".split())
SYNONYMS = {"max": "maximum", "min": "minimum", "freq": "frequency", "len": "length"}
REASK_MARKERS = re.compile(r"\b(rephrase|repeat|again|once more|let me put it|i('?m| am| was) asking|"
                           r"my question (is|was)|what i (mean|meant)|i mean|matlab|i'?m saying)\b", re.I)


ASK_AGAIN = re.compile(r"\b(explain (it |that |this )?(again|once more)|say (it |that )?again|come again|"
                       r"repeat (that|it)|didn'?t (get|understand|follow)( that| it| you)?|not (very )?clear|"
                       r"phir se (batao|samjhao|bolo)|dobara)\b", re.I)


def _stem(w: str) -> str:
    if w.endswith("sses"):
        w = w[:-2]
    elif w.endswith("ies") and len(w) > 4:
        w = w[:-3] + "y"
    elif w.endswith("s") and not w.endswith("ss") and len(w) > 3:
        w = w[:-1]
    for suf in ("ing", "ed"):
        if w.endswith(suf) and len(w) - len(suf) >= 3:
            w = w[:-len(suf)]
            break
    return w[:-1] + "i" if w.endswith("y") else w


def content_words(text: str) -> set[str]:
    out = set()
    for w in re.findall(r"[a-z0-9]+", text.lower()):
        w = SYNONYMS.get(w, w)
        if len(w) >= 3 and w not in STOPWORDS:
            out.add(_stem(w))
    return out


def reasks(latest: list[str], earlier: list[str]) -> bool:
    """Does any of `latest` (the speaker's turn, its newest line) re-ask a sentence of an `earlier`
    speaker turn? Tuned so a follow-up that reuses the topic's nouns doesn't count."""
    olds = [w for turn in earlier for sent in re.split(r"[.?!]+", turn) if len(w := content_words(sent)) >= 2]
    for text in latest:
        if ASK_AGAIN.search(text):  # "can you explain again": a re-ask of the last answer, no overlap needed
            return True
        new = content_words(text)
        if len(new) < 2:
            continue
        marked = bool(REASK_MARKERS.search(text))
        for old in olds:
            shared = len(new & old)
            f_new, f_old = shared / len(new), shared / len(old)
            if (new == old or (shared >= 3 and f_new >= 0.7 and f_old >= 0.5)
                    or (marked and shared >= 2 and f_new >= 0.4 and f_old >= 0.4)):
                return True
    return False


def parse_memo(text: str) -> dict | None:
    decoder = json.JSONDecoder()
    for m in re.finditer(r"\{", text):
        try:
            data, _ = decoder.raw_decode(text, m.start())
        except json.JSONDecodeError:
            continue
        if isinstance(data, dict) and "stage" in data:
            return {k: data.get(k) for k in MEMO_KEYS}
    return None


def memo_text(memo: dict, skip: tuple[str, ...] = ()) -> str:
    """Compact rendering for the card writer; empty fields (and `skip`) are left out."""
    lines = []
    for key in MEMO_KEYS:
        if key in skip:
            continue
        value = memo.get(key)
        if isinstance(value, list):
            value = "; ".join(str(v) for v in value if v)
        if value:
            lines.append(f"{key}: {value}")
    return "\n".join(lines)


class StateKeeper:
    def __init__(self, worker, transcript=None, screen=None) -> None:
        self.worker = worker
        self.transcript = transcript  # for the card writer's "Conversation" block
        self.screen = screen          # ScreenWatcher: its snapshot text joins updates when it changes
        self.memo: dict = {}
        self._events: list[str] = []
        self._task: asyncio.Task | None = None
        self._screen_hash = ""
        self.updates = 0
        # the card writer's "Conversation": whole turns (consecutive finals from one speaker merged), not
        # the last few STT fragments, which could cover under a minute of talk
        self.turns: list[list[str]] = []
        # the memo lands 2-3 s after a line, the card ~1 s: a card's memo usually misses the line it answers,
        # so its `rephrased` describes the previous one. Track coverage and hide that flag when it's stale.
        self._heard_count = 0
        self._memo_covers = 0
        self._reasked = False  # lexical re-ask check of the speaker's latest turn, for a stale memo
        self._failures = 0     # consecutive failed updates (their batch is re-queued, MAX_RETRIES)
        self._phase = 0        # bumps on reset_phase(); an update that started in an older phase is discarded

    def reset_phase(self, keep: str | None = None) -> dict:
        """A new meeting round starts: the old problem, approach, code and conversation would only mislead
        the next cards. Keeps `facts` (names and numbers stay true); `keep` is the speaker line that opened
        the phase, which belongs to it. Returns what was dropped, for the log."""
        dropped = {"turns": len(self.turns), "events": len(self._events), "stage": self.memo.get("stage")}
        facts = self.memo.get("facts") or []
        self._phase += 1
        self.memo = {"stage": "other", "facts": facts}
        self.turns = [["I", keep[-TURN_CHARS:]]] if keep else []
        self._events = [f"I: {keep}"] if keep else []
        self._screen_hash = ""  # the next screen is ingested fresh
        self._heard_count, self._memo_covers = len(self._events), 0
        self._reasked = False
        self._failures = 0
        if self._events and self.worker is not None:
            self._kick()  # the opening line goes into the fresh memo
        return dropped

    # events in

    def heard(self, speaker: str, text: str) -> None:
        who = "I" if speaker == "speaker" else "You"
        self._events.append(f"{who}: {text}")
        self._heard_count += 1
        if self.turns and self.turns[-1][0] == who:
            self.turns[-1][1] = (self.turns[-1][1] + " " + text)[-TURN_CHARS:]
        else:
            self.turns.append([who, text[-TURN_CHARS:]])
            del self.turns[:-CONTEXT_TURNS]
        if who == "I":
            self._reasked = reasks([self.turns[-1][1], text], [t for w, t in self.turns[:-1] if w == "I"])
        self._kick()

    def screenshot_pressed(self) -> None:
        self._events.append("(the user requested screen assistance)")
        self._kick(force_screen=True)

    def _kick(self, force_screen: bool = False) -> None:
        if force_screen:
            self._screen_hash = ""
        if self._task is None or self._task.done():
            self._task = asyncio.ensure_future(self._run())
            self._task.add_done_callback(self._on_task_done)

    def _kick_if_idle(self) -> None:
        """The wait_ready failure path returns without a live task; a quiet meeting has no next
        heard line to restart the loop, so wake it on a timer instead."""
        if (self._task is None or self._task.done()) and self._events:
            self._kick()

    def _on_task_done(self, task: asyncio.Task) -> None:
        if not task.cancelled():
            exc = task.exception()
            if exc:
                log_event("state_task_error", error=f"{type(exc).__name__}: {exc}"[:300])

    def _screen_event(self) -> str | None:
        snap = self.screen.snapshot if self.screen else None
        if not snap or not snap.text:
            return None
        digest = hashlib.sha1(snap.text.encode("utf-8", "replace")).hexdigest()
        if digest == self._screen_hash:
            return None
        self._screen_hash = digest
        return f"Screen (OCR; {snap.app} - {snap.title[:80]}):\n{snap.text[:SCREEN_CHARS]}"

    async def _run(self) -> None:
        while self._events:
            await asyncio.sleep(BATCH_DELAY)
            batch, self._events = self._events, []
            lines, screen_hash = list(batch), self._screen_hash  # what a failed update puts back
            covers = self._heard_count  # heard lines this update will have folded in
            phase = self._phase
            screen = self._screen_event()
            if screen:
                batch.append(screen)
            if not await self.worker.wait_ready(30):
                log_event("state_skipped", reason="state worker not ready", events=len(batch))
                self._requeue(lines, screen_hash, phase)
                asyncio.get_running_loop().call_later(5, self._kick_if_idle)  # a quiet meeting has no
                return  # next heard line to restart the loop
            t0 = time.monotonic()
            msg = f"Memo: {json.dumps(self.memo, ensure_ascii=False)}\n\nNew events:\n" + "\n".join(batch)
            try:
                text = await asyncio.wait_for(self._ask(msg), ASK_TIMEOUT)
            except Exception as exc:  # the cards still work without a fresh memo
                log_event("state_error", error=f"{type(exc).__name__}: {exc}"[:300])
                if isinstance(exc, TimeoutError):
                    try:  # end the hung turn so the next update isn't queued behind it
                        await self.worker.interrupt()
                    except Exception:
                        pass
                self._requeue(lines, screen_hash, phase)
                continue
            if phase != self._phase:  # the phase changed while it ran: this memo describes the old one
                log_event("state_discarded", events=len(batch))
                continue
            memo = parse_memo(text)
            if memo is None:
                log_event("state_error", error="no memo JSON", reply=text[:300])
                self._requeue(lines, screen_hash, phase)
                continue
            self._failures = 0
            self.memo = memo
            self._memo_covers = covers
            self.updates += 1
            log_event("state", memo=memo, events=batch, seconds=round(time.monotonic() - t0, 2), covers=covers)

    def _requeue(self, lines: list[str], screen_hash: str, phase: int) -> None:
        """Put a failed batch back in front of newer events (bounded), so its lines still reach the memo
        and `_memo_covers` never counts lines the memo hasn't folded in. A batch from an older phase is dropped."""
        if phase != self._phase:
            return
        self._failures += 1
        if self._failures > MAX_RETRIES:
            log_event("state_dropped", events=len(lines), failures=self._failures)
            self._failures = 0
            return
        self._events[:0] = lines
        dropped = len(self._events) - MAX_QUEUED
        if dropped > 0:  # keep the retried (oldest) batch; the newest events go
            del self._events[MAX_QUEUED:]
            log_event("state_trimmed", dropped=dropped, kept=MAX_QUEUED)
        self._screen_hash = screen_hash  # resend the screen text that batch carried

    async def _ask(self, msg: str) -> str:
        turn = await self.worker.send(msg, priority=None if self.worker.is_free else "now")
        out = []
        async for ev in turn:
            if isinstance(ev, TextDelta):
                out.append(ev.text)
            elif isinstance(ev, MessageStop):
                break
            elif isinstance(ev, TurnResult) and not ev.ok:
                raise RuntimeError(ev.error)
            elif isinstance(ev, WorkerError):
                raise RuntimeError(ev.message)
        return "".join(out)

    # context out

    def context(self, with_screen: bool = False) -> str:
        """State, the latest conversation lines and (for screen questions) the screen text."""
        parts = []
        stale = self._memo_covers < self._heard_count  # doesn't include the line being answered yet
        if self.memo or (stale and self._reasked):
            # a stale memo's `rephrased` describes the previous line, but a re-ask that was already flagged
            # must not vanish while the memo catches up (it hid the flag on 93 of 94 asks): keep a true flag,
            # and let the lexical check add one
            memo = dict(self.memo, rephrased=True if (self.memo.get("rephrased") or self._reasked) else None) \
                if stale else self.memo
            parts.append("State:\n" + memo_text(memo))
        rows = [f"{who}: {text}" for who, text in self.turns]
        if not rows and self.transcript is not None:  # replays and tests that only fill the transcript
            rows = [f"{'I' if r['speaker'] == 'speaker' else 'You'}: {r['text']}"
                    for r in self.transcript.recent()[-8:]]
        if rows:
            parts.append(f"Conversation, last {len(rows)} turns (latest last; I = other speaker, "
                         "You = user):\n" + "\n".join(rows))
        snap = self.screen.snapshot if self.screen else None
        if with_screen and snap and snap.text:
            parts.append(f"Screen text ({snap.app} - {snap.title[:80]}):\n{snap.text[:SCREEN_CHARS]}")
        return "\n\n".join(parts)
