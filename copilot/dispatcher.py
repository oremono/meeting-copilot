"""Routes questions to warm workers and turns streamed answers into cards.

Rules for back-to-back and connected questions:
- a question within merge_window of an unfinished one, or within
  combine_window with a follow-up cue, is combined with it and re-sent to the
  same worker with priority "now";
- a follow-up of an answered question prefers the worker that holds its
  context, waiting up to tail_wait, else goes to another worker with the
  parent inlined;
- anything else goes to a free worker (preferring one without the active
  thread) or waits as a queued card.
"""

import asyncio
import math
import time
from collections import deque
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Protocol

from .cards import AnswerParser, Card, Code, CodeBlock, CodeClose, CodeOpen, Header, Section, Segment, Skip, Text, \
    card_words
from .followup import is_followup_fragment
from .llm.protocol import MessageStop, TextDelta, TurnResult, WorkerError
from .llm.worker import WorkerNotReady
from .session_log import log_event

# A refused send (the picked worker went down first) goes back in the queue this many times, then fails the
# card. A guess: one recycle or restart is over in a few seconds, and the other worker is usually free.
MAX_SEND_REQUEUES = 3


class Worker(Protocol):
    name: str
    generation: int
    on_free: Callable | None

    @property
    def is_free(self) -> bool: ...

    async def send(self, text: str, images: list[bytes] = (), priority: str | None = None): ...

    async def interrupt(self) -> None: ...


class Listener(Protocol):
    def card_added(self, card: Card) -> None: ...

    def card_updated(self, card: Card) -> None: ...

    def card_removed(self, card: Card) -> None: ...


@dataclass(eq=False)
class Request:
    card: Card  # shown from the moment the question arrives
    text: str
    images: list[bytes]
    asked_at: float
    parent: Card | None = None
    preferred: Worker | None = None
    wait_until: float = 0.0
    worker: Worker | None = None
    cancelled: bool = False
    skipped: bool = False
    answered: bool = False  # message_stop seen
    target: tuple[Card, Section] | None = None
    extra_cards: list[Card] = field(default_factory=list)
    cont_sections: list[tuple[Card, Section]] = field(default_factory=list)
    routed: str | None = None  # "new" | "followup" when the gate decided; None = heuristics
    send_failures: int = 0  # sends refused with WorkerNotReady so far; each put it back in the queue

    @property
    def anchor(self) -> Card:
        """The card a follow-up of this request threads onto: the last one it wrote."""
        return self.target[0] if self.target else self.card

    def touched(self) -> list[Card]:
        cards = [self.card, *self.extra_cards, *(c for c, _ in self.cont_sections)]
        return list(dict.fromkeys(cards))


class Dispatcher:
    def __init__(self, workers: list[Worker], listener: Listener, *,
                 clock: Callable[[], float] = time.monotonic,
                 merge_window: float = 1.5, combine_window: float = 8.0,
                 followup_window: float = 45.0, tail_wait: float = 2.0,
                 recent_count: int = 3, parent_excerpt: int = 300,
                 context: Callable[[bool], str] | None = None,
                 on_skip: Callable[[Card], None] | None = None) -> None:
        self.cards: list[Card] = []
        self._context = context  # (screen attached?) -> State / Conversation / Screen text block
        self._on_skip = on_skip  # a SKIP removes the card; lets the UI say so briefly
        self._workers = workers
        self._listener = listener
        self._clock = clock
        self._merge_window = merge_window
        self._combine_window = combine_window
        self._followup_window = followup_window
        self._tail_wait = tail_wait
        self._recent_count = recent_count
        self._parent_excerpt = parent_excerpt
        self._queue: deque[Request] = deque()
        self._live: set[Request] = set()
        self._reserved: set[Worker] = set()
        self._tasks: set[asyncio.Task] = set()
        self._last: Request | None = None
        self._thread_worker: Worker | None = None  # worker of the latest started request
        for w in workers:
            w.on_free = lambda _w: self._pump()

    # public API

    async def ask(self, text: str, images: list[bytes] = ()) -> Card:
        text = " ".join(text.split())
        now = self._clock()
        last = self._last
        gap = now - last.asked_at if last else math.inf
        cue = is_followup_fragment(text)

        if last and not last.cancelled and not last.skipped and not last.answered and (
                gap < self._merge_window or (gap < self._combine_window and cue)):
            return await self._combine(last, text, list(images), now)

        parent = None
        if last and not last.cancelled and not last.skipped and gap < self._followup_window and cue:
            anchor = last.anchor
            if anchor in self.cards and anchor.state in ("answering", "done"):
                parent = anchor

        card = Card(question=text, followup_of=parent.id if parent else None)
        self._add(card)
        req = Request(card, text, list(images), now, parent=parent)
        if parent:
            pw = self._worker_named(parent.worker)
            if pw and pw.generation == parent.worker_generation:
                req.preferred = pw
                req.wait_until = now + self._tail_wait
                asyncio.get_running_loop().call_later(self._tail_wait + 0.05, self._pump)
        self._last = req
        self._queue.append(req)
        self._pump()
        return card

    async def ask_routed(self, text: str, images: list[bytes] = (), parent: Card | None = None) -> Card:
        """The gate already decided: a new card, or a follow-up threaded into `parent`. No heuristics run.

        The parent's question and answer always travel inline, so any worker can take it; the
        parent's own worker is used only if it happens to be free right now.
        """
        text = " ".join(text.split())
        now = self._clock()
        parent = parent if parent in self.cards else None
        card = Card(question=text, followup_of=parent.id if parent else None)
        self._add(card)
        req = Request(card, text, list(images), now, parent=parent, wait_until=now,
                      routed="followup" if parent else "new")
        if parent:
            pw = self._worker_named(parent.worker)
            if pw and pw.generation == parent.worker_generation:
                req.preferred = pw
        self._last = req
        self._queue.append(req)
        self._pump()
        return card

    async def combine_into(self, card: Card, text: str, images: list[bytes] = ()) -> Card:
        """Re-ask the question behind `card` with `text` appended; a follow-up if it already finished."""
        req = self._request_for(card)
        if req and not req.answered and not req.cancelled:
            return await self._combine(req, " ".join(text.split()), list(images), self._clock())
        return await self.ask_routed(text, images, parent=card)

    @property
    def inflight(self) -> tuple[Card, float] | None:
        """The newest unanswered question's card and how long ago it was asked."""
        pending = [r for r in (*self._live, *self._queue) if not (r.answered or r.cancelled or r.skipped)]
        if not pending:
            return None
        req = max(pending, key=lambda r: r.asked_at)
        return req.anchor, self._clock() - req.asked_at

    def _request_for(self, card: Card) -> Request | None:
        reqs = [r for r in (*self._live, *self._queue) if card in r.touched() and not r.cancelled]
        return max(reqs, key=lambda r: r.asked_at) if reqs else None

    async def dismiss(self, card: Card) -> None:
        for req in list(self._queue):
            if card in req.touched():
                req.cancelled = True
                self._queue.remove(req)
        for req in list(self._live):
            if req.answered or req.cancelled or card not in req.touched():
                continue
            if card is not req.anchor:
                continue  # a card it already finished writing (an earlier @@NEW, a CONT parent): just remove it
            # the card it is writing now, a CONT parent included: stop the stream, settle the siblings
            req.cancelled = True
            for other in req.touched():
                if other is not card and other in self.cards and other.state == "answering":
                    other.state = "done"
                    self._safe_listener("card_updated", other)
            if req.worker:
                await req.worker.interrupt()
        if card in self.cards:
            self._remove(card, "cancelled")

    async def clear(self) -> None:
        for card in list(self.cards):
            await self.dismiss(card)

    # routing

    def _pump(self) -> None:
        now = self._clock()
        for req in list(self._queue):
            if req.cancelled:
                self._queue.remove(req)
                continue
            worker = self._pick(req, now)
            if worker is None:
                continue
            self._queue.remove(req)
            # a restarted preferred worker has no history: inline the parent then too
            inline_parent = req.parent is not None and (req.routed is not None or worker is not req.preferred
                                                        or worker.generation != req.parent.worker_generation)
            self._start(req, worker, inline_parent)

    def _pick(self, req: Request, now: float) -> Worker | None:
        if req.preferred:
            if req.preferred.is_free and req.preferred not in self._reserved:
                return req.preferred
            if now < req.wait_until:
                return None
        free = [w for w in self._workers if w.is_free and w not in self._reserved]
        if not free:
            return None
        # keep the worker holding the latest thread free for its follow-ups
        free.sort(key=lambda w: w is self._thread_worker)
        return free[0]

    @property
    def busy(self) -> bool:
        return bool(self._queue or self._live)

    def _start(self, req: Request, worker: Worker, inline_parent: bool, priority: str | None = None) -> None:
        req.worker = worker
        self._thread_worker = worker
        self._live.add(req)
        if priority is None:
            self._reserved.add(worker)
        task = asyncio.create_task(self._run(req, worker, inline_parent, priority))
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)
        req.card.state = "answering"
        req.card.worker = worker.name
        req.card.worker_generation = worker.generation
        # after the task exists: a raising listener can no longer leave the request in _live with no _run
        self._safe_listener("card_updated", req.card)

    async def _run(self, req: Request, worker: Worker, inline_parent: bool, priority: str | None) -> None:
        try:
            if req.cancelled:  # dismissed in the pick→send window: the question must not reach the CLI
                return
            try:
                prompt = self._compose(req, inline_parent)
                try:
                    turn = await worker.send(prompt, req.images, priority)
                except Exception as exc:
                    # the worker went down between the pick and the send: another worker may still take it
                    requeue = isinstance(exc, WorkerNotReady) and not req.cancelled \
                        and req.send_failures < MAX_SEND_REQUEUES
                    log_event("ask_failed", card=req.card.id, worker=worker.name,
                              error=f"{type(exc).__name__}: {exc}"[:300], requeued=requeue,
                              attempt=req.send_failures + 1)
                    if requeue:
                        self._requeue(req, worker)
                        return  # the finally below pumps: a worker that is free now takes it
                    raise
                # logged once the send went through, so a requeued request has one ask row per delivery
                log_event("ask", card=req.card.id, worker=worker.name, prompt=prompt, images=len(req.images),
                          inline_parent=inline_parent, priority=priority, routed=req.routed,
                          queued_s=round(self._clock() - req.asked_at, 2))
            finally:
                self._reserved.discard(worker)
            await self._consume(req, turn)
        except Exception as exc:  # a failed send (or prompt build) must not kill the dispatcher
            self._fail(req, f"{type(exc).__name__}: {exc}")
        finally:
            self._live.discard(req)
            self._pump()  # a released reservation (failed send) has no on_free of its own

    def _requeue(self, req: Request, failed: Worker) -> None:
        """Put a request whose send was refused back in the queue, as if it had never been picked."""
        req.send_failures += 1
        req.worker = None
        if req.preferred is failed:  # waiting for a worker that is down helps nobody; any free one takes it
            req.preferred = None
        req.card.state = "queued"
        self._safe_listener("card_updated", req.card)
        self._queue.appendleft(req)  # it was first in line when it was picked

    async def _combine(self, last: Request, text: str, images: list[bytes], now: float) -> Card:
        merged = Request(last.card, f"{last.text} {text}", last.images + images, now,
                         parent=last.parent, preferred=last.preferred, wait_until=last.wait_until,
                         routed=last.routed)
        last.cancelled = True
        self._reset_output(last)
        merged.card.question = merged.text
        merged.card.title = ""
        if self._last is last:  # combine_into may merge an older request; the newest stays _last
            self._last = merged
        if last in self._queue:
            self._queue[self._queue.index(last)] = merged
            self._safe_listener("card_updated", merged.card)
            self._pump()
        elif last.worker is not None and getattr(last.worker, "is_ready", True):
            self._start(merged, last.worker, inline_parent=False, priority="now")
        elif last.worker is not None:  # its worker just went down (restart/crash): queue for whichever is free
            self._queue.append(merged)
            self._safe_listener("card_updated", merged.card)
            self._pump()
        return merged.card

    def _compose(self, req: Request, inline_parent: bool) -> str:
        parts = []
        context = self._context(bool(req.images)) if self._context else ""
        if context:  # without it the card writer only saw the question and filled the gap with noise
            parts.append(context)
        own = set(req.touched())
        recent = [c for c in self.cards if c not in own and c.state in ("answering", "done")][-self._recent_count:]
        if req.parent in self.cards and req.parent not in recent:
            recent.insert(0, req.parent)
        if recent:
            parts.append("Recent:\n" + "\n".join(
                f"- #{c.id} Q: {c.label} | A: {c.first_line()[:160]}" for c in recent))
        if req.parent and inline_parent:
            parts.append(f"Previous question (#{req.parent.id}): {req.parent.question}\n"
                         f"Previous answer (start): {req.parent.answer_text()[:self._parent_excerpt]}")
        if req.routed:  # the gate already judged it a question; a card-writer SKIP would lose it
            parts.append("(Gate: this is a question for the user. Answer it, do not SKIP.)")
        parts.append(f"Question: {req.text}")
        return "\n\n".join(parts)

    # streaming answers into cards

    async def _consume(self, req: Request, turn) -> None:
        parser = AnswerParser()
        sent, raw, result = self._clock(), [], None
        async for ev in turn:
            if isinstance(ev, TextDelta):
                if not raw:
                    log_event("first_token", card=req.card.id, after_send_s=round(self._clock() - sent, 2),
                              after_asked_s=round(self._clock() - req.asked_at, 2))
                raw.append(ev.text)
            elif isinstance(ev, TurnResult):
                result = ev
            if req.cancelled:
                continue
            if isinstance(ev, TextDelta):
                for seg in parser.feed(ev.text):
                    self._apply(req, seg)
            elif isinstance(ev, MessageStop):
                for seg in parser.finish():
                    self._apply(req, seg)
                self._complete(req)
            elif isinstance(ev, TurnResult):
                for seg in parser.finish():  # a turn without MessageStop still owes its buffered tail
                    self._apply(req, seg)
                if not ev.ok and not turn.cancel_requested and not req.answered:  # done cards stay done
                    self._fail(req, ev.error)
                elif not req.answered:
                    self._complete(req)
            elif isinstance(ev, WorkerError) and not req.answered:
                self._fail(req, ev.message)
        text = "".join(raw)
        log_event("answer", card=req.card.id, text=text, words=card_words(text),
                  seconds=round(self._clock() - sent, 2),
                  skipped=req.skipped, cancelled=req.cancelled,
                  error=next((c.error for c in req.touched() if c.error), None),
                  result_error=result.error if result and not result.ok else None,
                  cost_usd=result.cost_usd if result else None, usage=result.usage if result else None)

    def _apply(self, req: Request, seg: Segment) -> None:
        if isinstance(seg, Skip):
            req.skipped = True
            if req.card in self.cards:
                self._remove(req.card, "skipped")
                if self._on_skip:
                    try:
                        self._on_skip(req.card)
                    except Exception as exc:  # a UI notice must not fail the request
                        log_event("on_skip_error", card=req.card.id, error=repr(exc))
            return
        if isinstance(seg, Header):
            self._open_section(req, seg.kind, seg.title, seg.ref)
            return
        if req.target is None:
            self._open_section(req, "NEW", "")
        card, section = req.target
        if isinstance(seg, Text):
            section.add_text(seg.text)
        elif isinstance(seg, CodeOpen):
            section.open_code(seg.lang)
        elif isinstance(seg, Code):
            section.add_code(seg.text)
        elif isinstance(seg, CodeClose):
            section.close_code()
        self._safe_listener("card_updated", card)

    def _open_section(self, req: Request, kind: str, title: str, ref: int | None = None) -> None:
        # the model names the parent ("@@CONT #4"); the routing guess is the fallback
        parent = next((c for c in self.cards if c.id == ref and c not in req.touched()), None) \
            if ref is not None else None
        if parent is None and req.parent in self.cards:
            parent = req.parent
        # when the gate routed it, its decision beats the answer model's header
        if req.routed == "followup" and kind == "NEW" and req.target is None:
            kind = "CONT"
        elif req.routed == "new" and kind == "CONT":
            kind = "NEW"
        if kind == "CONT" and parent is not None:
            section = Section(title or req.text, followup=True)
            parent.sections.append(section)
            parent.state = "answering"
            parent.error = ""  # a new revision replaces an earlier failure
            req.cont_sections.append((parent, section))
            req.target = (parent, section)
            if req.card in self.cards and not req.card.sections:
                log_event("card_merged", card=req.card.id, into=parent.id)  # its ask/answer rows belong to `into`
                self._remove(req.card, "merged")
            self._safe_listener("card_updated", parent)
            return
        if req.card in self.cards and not req.card.sections:
            card = req.card
            card.title = title
        else:
            card = Card(question=title or req.text, title=title, state="answering",
                        worker=req.card.worker, worker_generation=req.card.worker_generation)
            self._add(card)
            req.extra_cards.append(card)
        section = Section(title)
        card.sections.append(section)
        req.target = (card, section)
        self._safe_listener("card_updated", card)

    def _close_unclosed_code(self, req: Request) -> None:
        """Error/cancel can leave a fence unclosed; an open CodeBlock keeps the card labeled "streaming"."""
        for card in req.touched():
            for section in card.sections:
                if section.blocks and isinstance(section.blocks[-1], CodeBlock) \
                        and not section.blocks[-1].closed:
                    section.close_code()

    def _complete(self, req: Request) -> None:
        req.answered = True
        for parent, section in req.cont_sections:
            if not section.blocks and section in parent.sections:
                parent.sections.remove(section)  # an empty revision would blank the parent on screen
                if parent in self.cards:
                    self._safe_listener("card_updated", parent)
        self._close_unclosed_code(req)
        if req.card in self.cards and not any(s.blocks for s in req.card.sections):
            req.card.state = "error"  # an empty answer: say so instead of a blank "done" card
            req.card.error = "empty answer"
            self._safe_listener("card_updated", req.card)
        for card in req.touched():
            if card in self.cards and card.state == "answering":
                card.state = "done"
                card.error = ""
                self._safe_listener("card_updated", card)

    def _fail(self, req: Request, message: str) -> None:
        req.answered = True
        if req.cancelled:  # its card was dismissed or belongs to the merged request now
            return
        self._close_unclosed_code(req)
        parents = [c for c, _ in req.cont_sections]
        # a failed revision must not mark the parent's earlier good answer: the follow-up's own card shows it
        card = req.target[0] if req.target and req.target[0] not in parents else req.card
        for parent, section in req.cont_sections:
            if not section.blocks and section in parent.sections:
                parent.sections.remove(section)  # an empty revision would blank the parent on screen
                if parent in self.cards:
                    self._safe_listener("card_updated", parent)
        for other in req.touched():
            if other is not card and other in self.cards and other.state == "answering":
                other.state = "done"
                self._safe_listener("card_updated", other)
        if card not in self.cards:
            self._add(card)
        card.state = "error"
        card.error = message
        self._safe_listener("card_updated", card)

    def _reset_output(self, req: Request) -> None:
        for parent, section in req.cont_sections:
            if section in parent.sections:
                parent.sections.remove(section)
                if parent.state == "answering":
                    parent.state = "done"
                if parent in self.cards:  # a dismissed parent must not come back as code tabs
                    self._safe_listener("card_updated", parent)
        for card in req.extra_cards:
            if card in self.cards:
                self._remove(card, "merged")
        req.card.sections.clear()
        req.card.state = "queued"
        if req.card not in self.cards:
            self._add(req.card)

    # card list

    def _safe_listener(self, method: str, card: Card) -> None:
        """A bug in a UI callback must not fail the request or wedge the dispatcher."""
        try:
            getattr(self._listener, method)(card)
        except Exception as exc:
            log_event("listener_error", card=card.id, method=method, error=repr(exc))

    def _add(self, card: Card) -> None:
        self.cards.append(card)
        self._safe_listener("card_added", card)

    def _remove(self, card: Card, state: str) -> None:
        card.state = state
        self.cards.remove(card)
        self._safe_listener("card_removed", card)

    def _worker_named(self, name: str | None) -> Worker | None:
        return next((w for w in self._workers if w.name == name), None)
