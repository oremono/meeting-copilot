"""Console front end for the bridge: feeds questions to the dispatcher and prints cards.

  .venv\\Scripts\\python -u -m copilot.console              # scripted mock meeting
  .venv\\Scripts\\python -u -m copilot.console --interactive  # type questions; empty line quits
"""

import argparse
import asyncio
import os
import subprocess
import sys
import threading
import time
from pathlib import Path

from dotenv import load_dotenv

from . import session_log
from .cards import Card, CodeBlock, TextBlock
from .dispatcher import Dispatcher
from .director import Director
from .jev_gate import JevGate
from .listening import ListenController
from .llm.prompt import build_system_prompt
from .llm.worker import ClaudeWorker
from .screen_context import ScreenWatcher
from .transcript import Transcript

ROOT = Path(__file__).resolve().parent.parent
WORKDIR = ROOT / "workdir"
SPEAK = ROOT / "spikes" / "speak.ps1"

# spoken through the speakers by Windows SAPI for --listen --speak; "pause:N" waits N ms
SPOKEN = [
    "Can you hear me okay?", "pause:2500",
    "How would you design a rate limiter for a public API?", "pause:1200",
    "And how would it work across multiple servers?", "pause:9000",
    "Write a function that checks whether a string is a palindrome.", "pause:9000",
    "What about doing it without allocating a new string?", "pause:9000",
    "Tell me about a time you disagreed with your manager.",
]

# (seconds after start, question); the gaps exercise skip, combine, follow-up, queueing
SCRIPT = [
    (0.0, "Can you hear me okay?"),
    (2.0, "How would you design a rate limiter for a public API?"),
    (4.5, "And how would it work across multiple servers?"),
    (14.0, "What's the difference between a process and a thread?"),
    (16.5, "Write a function that checks whether a string is a palindrome, ignoring non-alphanumeric characters."),
    (17.5, "Explain the CAP theorem."),
    (28.0, "What about doing it without allocating a new string?"),
    (38.0, "What's a mutex and what's a semaphore?"),
]


class ConsoleListener:
    def __init__(self, t0: float) -> None:
        self.t0 = t0
        self.asked: dict[int, float] = {}
        self.first: dict[int, float] = {}
        self.states: dict[int, str] = {}

    def _log(self, msg: str) -> None:
        print(f"[{time.perf_counter() - self.t0:6.2f}s] {msg}")

    def card_added(self, card: Card) -> None:
        self.asked.setdefault(card.id, time.perf_counter())
        self._log(f"#{card.id} added: {card.question[:70]}")

    def card_updated(self, card: Card) -> None:
        if card.id not in self.first and card.sections and any(
                (b.text if isinstance(b, TextBlock) else b.code) for s in card.sections for b in s.blocks):
            self.first[card.id] = time.perf_counter()
            start = self.asked.get(card.id, self.t0)
            self._log(f"#{card.id} first text after {self.first[card.id] - start:.2f}s")
        if self.states.get(card.id) != card.state:
            self.states[card.id] = card.state
            extra = f" on {card.worker}" if card.state == "answering" else ""
            extra += f": {card.error}" if card.error else ""
            self._log(f"#{card.id} {card.state}{extra} | {card.label[:60]}")

    def card_removed(self, card: Card) -> None:
        self._log(f"#{card.id} removed ({card.state}) | {card.question[:60]}")


def render(card: Card) -> str:
    lines = [f"── #{card.id} [{card.state}] {card.label}  (worker {card.worker})"]
    for section in card.sections:
        if section.followup:
            lines.append(f"   ↳ follow-up: {section.title}")
        for block in section.blocks:
            if isinstance(block, CodeBlock):
                lines.append(f"   [code → pane, {block.line_count} lines, {block.lang or 'text'}]")
                lines += ["   │ " + ln for ln in block.code.rstrip("\n").splitlines()]
            else:
                lines += ["   " + ln for ln in block.text.strip().splitlines()]
    return "\n".join(lines)


async def _cleanup(log, what: str, aw) -> None:
    """Awaits one teardown step; a failure is logged so the later steps still run."""
    try:
        await aw
    except Exception as exc:
        log(f"!! {what} cleanup failed: {type(exc).__name__}: {exc}")


async def listen(dispatcher: Dispatcher, listener: ConsoleListener, args: argparse.Namespace) -> None:
    last_partial = [0.0]

    def on_partial(text: str) -> None:
        director.speaker_active()
        if time.perf_counter() - last_partial[0] > 0.7:  # throttle console noise
            last_partial[0] = time.perf_counter()
            listener._log(f"~ {text[-90:]}")

    asks: set[asyncio.Future] = set()
    key = os.environ.get("TYPESAFE_API_KEY", "")
    gate = JevGate(key) if key and not args.no_jev else None
    screen = ScreenWatcher()

    def on_decision(d) -> None:
        v = d.verdict
        detail = (f" type={v.type}({v.type_p:.2f}) parent={v.parent}({v.parent_p:.2f}) "
                  f"screen={v.needs_screen:.2f} mode={v.mode} kind={v.kind} jev={v.seconds:.2f}s") if v else ""
        listener._log(f"   gate: {d.action}{f' #{d.card_id}' if d.card_id else ''}{detail}")

    director = Director(dispatcher, gate, Transcript(), screen=screen, on_decision=on_decision)

    def on_question(text: str, stt_delay: float) -> None:
        listener._log(f">> heard (end of speech +{stt_delay:.2f}s): {text}")
        fut = asyncio.ensure_future(director.speaker_said(text))
        asks.add(fut)
        fut.add_done_callback(asks.discard)

    def on_user(text: str) -> None:
        listener._log(f"<< you: {text}")
        director.user_said(text)

    ctl = ListenController(on_question, on_partial, lambda e: listener._log(f"!! {e}"), device=args.device,
                           on_user=None if args.no_mic else on_user, prefilter=gate is None)
    try:
        await ctl.start()
        screen.start()
        if gate:
            await gate.warm()
        listener._log(f"listening on {ctl.device_label}" + (f" + mic {ctl.mic_label}" if ctl.mic_label else "")
                      + (" · gate: jev" if gate else " · gate: heuristics"))
        if args.speak:
            speaker = await asyncio.create_subprocess_exec(
                "powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", str(SPEAK), *SPOKEN,
                creationflags=subprocess.CREATE_NO_WINDOW)
            await speaker.wait()
            await asyncio.sleep(6)  # endpointing plus UtteranceEnd for the last turn
            for result in await asyncio.gather(*asks, return_exceptions=True):
                if isinstance(result, Exception):
                    listener._log(f"!! question failed: {type(result).__name__}: {result}")
        else:
            print("listening; press Ctrl+C to stop")
            try:
                await asyncio.Event().wait()
            except asyncio.CancelledError:
                pass
        while dispatcher.busy:
            await asyncio.sleep(0.2)
    finally:
        await _cleanup(listener._log, "listen", ctl.stop())
        pending = list(asks)
        for fut in pending:
            fut.cancel()
        await asyncio.gather(*pending, return_exceptions=True)
        await _cleanup(listener._log, "screen", screen.stop())
        if gate:
            listener._log(f"jev: {gate.calls} calls, {gate.input_tokens} input tokens, ${gate.cost_usd:.5f}, "
                          f"{gate.failures} failed")
            await _cleanup(listener._log, "gate", gate.close())


def _start_session(args: argparse.Namespace) -> None:
    """A session record as copilot.main keeps (COPILOT_SESSION and COPILOT_SESSION_T0 honoured);
    a logging failure costs the record, never the console."""
    try:
        session = session_log.current
        if session is None:  # a wrapper may have started one already: one run, one events.jsonl
            session = session_log.start()
            print(f"session {session.id}")
        session_log.log_event("app_ready", front="console", args=vars(args), session=session.id)
    except Exception as exc:
        print(f"!! no session log: {type(exc).__name__}: {exc}")


async def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--interactive", action="store_true")
    ap.add_argument("--listen", action="store_true", help="questions come from loopback audio via Deepgram")
    ap.add_argument("--speak", action="store_true", help="with --listen: SAPI speaks a mock meeting")
    ap.add_argument("--device", help="loopback device name substring (default: default output)")
    ap.add_argument("--no-mic", action="store_true", help="don't capture your own speech")
    ap.add_argument("--no-jev", action="store_true", help="use the heuristic gates instead of Jev")
    ap.add_argument("--workers", type=int, default=2)
    ap.add_argument("--context-file", type=Path, help="optional reference text to send to the answer model")
    ap.add_argument("--model", default="claude-sonnet-5-5")
    args = ap.parse_args()
    load_dotenv(ROOT / ".env")
    _start_session(args)

    prompt =build_system_prompt(args.context_file)
    workers = [ClaudeWorker(chr(ord("A") + i), system_prompt=prompt, workdir=WORKDIR, model=args.model)
               for i in range(args.workers)]
    try:
        t_start = time.perf_counter()
        await asyncio.gather(*(w.start() for w in workers))
        print(f"{len(workers)} workers warm in {time.perf_counter() - t_start:.1f}s")

        t0 = time.perf_counter()
        listener = ConsoleListener(t0)
        dispatcher = Dispatcher(workers, listener)

        if args.listen:
            await listen(dispatcher, listener, args)
        elif args.interactive:
            loop = asyncio.get_running_loop()
            lines: asyncio.Queue[str] = asyncio.Queue()
            threading.Thread(target=lambda: [loop.call_soon_threadsafe(lines.put_nowait, ln.rstrip("\n"))
                                             for ln in sys.stdin], daemon=True).start()
            while (q := await lines.get()).strip():
                await dispatcher.ask(q)
        else:
            for at, question in SCRIPT:
                await asyncio.sleep(max(0.0, at - (time.perf_counter() - t0)))
                listener._log(f">> {question}")
                await dispatcher.ask(question)

        while dispatcher.busy:
            await asyncio.sleep(0.2)
        print("\n================ cards ================")
        for card in dispatcher.cards:
            print(render(card) + "\n")
    finally:
        results = await asyncio.gather(*(w.stop() for w in workers), return_exceptions=True)
        for w, result in zip(workers, results):
            if isinstance(result, Exception):
                print(f"!! worker {w.name} cleanup failed: {type(result).__name__}: {result}")


if __name__ == "__main__":
    asyncio.run(main())
