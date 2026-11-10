"""Overlay app: warm workers, dispatcher, cards window, code pane and global hotkeys.

  .venv\\Scripts\\python -u -m copilot.main                 # hotkeys only (STT is milestone 1)
  .venv\\Scripts\\python -u -m copilot.main --demo          # play the scripted mock meeting
  .venv\\Scripts\\python -u -m copilot.main --stdin         # type questions in the console
  .venv\\Scripts\\python -u -m copilot.main --listen        # start listening (Ctrl+Alt+L toggles)
  .venv\\Scripts\\python -u -m copilot.main --demo --snapshot out
      # after the demo, save window grabs and a screen capture to out\\ and quit
  .venv\\Scripts\\python -u -m copilot.main --place-once --snapshot out
      # place the windows once, save the grid shot and a capture, quit
  scripts\\start.ps1 --listen
      # same flags, under the supervisor (copilot/supervisor.py) and pythonw: no taskbar button,
      # Ctrl+Alt+Shift+K kills / restarts; output goes to logs\\copilot.log
"""

if __name__ == "__main__":  # before the heavy imports, so an import error under pythonw reaches the log
    from copilot.logfile import log_to_file_without_console
    log_to_file_without_console("copilot")

import argparse  # noqa: E402
import asyncio
import os
import subprocess
import sys
import threading
import time
import traceback
from pathlib import Path

import qasync
from dotenv import load_dotenv
from PySide6.QtCore import QTimer
from PySide6.QtGui import QCursor, QGuiApplication
from PySide6.QtWidgets import QApplication

from .cards import Card
from .console import ROOT, SCRIPT, WORKDIR
from .dispatcher import Dispatcher
from .exit_codes import CLOSE_EXIT_CODE
from .layout import (LAYOUT_PROMPT, annotate, cells_of, draw_grid, inside, keep_clear, propose, to_rect, work_hint,
                     work_zone)
from . import session_log
from .logfile import LOGS, log_to_file_without_console
from .session_log import RECORD_RATE, WavRecorder, log_event
from .stt.deepgram import MEETING_KEYTERMS
from .director import Director
from .jev_gate import JevGate
from .listening import ListenController
from .screen_context import ScreenWatcher, foreground
from .state_keeper import STATE_PROMPT, StateKeeper
from .transcript import Transcript
from .llm.prompt import build_system_prompt
from .llm.worker import ClaudeWorker
from .screenshot import grab_monitor_image, png_bytes
from .ui.code_pane import CodePane
from .ui.hotkeys import HotkeyThread
from .ui.overlay import CardsWindow

# explicit ids, not the `haiku`/`sonnet` aliases: an alias moves with the CLI (`haiku` gave 4.5, which wrote the
# bad memo seeds). Sonnet passed 17 of 18 hard DB questions as the card writer; Haiku 4.5 passed 2.
WRITER_MODEL = "claude-sonnet-5-5"
STATE_MODEL = "claude-haiku-5-5"
LAYOUT_MODEL = "claude-sonnet-5-5"

HOTKEYS: dict[str, str | list[str]] = {
    "listen": "ctrl+alt+l",
    "screenshot": "ctrl+alt+s",
    "place": "ctrl+alt+p",
    "click_through": "ctrl+alt+t",
    "clear": "ctrl+alt+c",
    "dismiss": "ctrl+alt+x",
    "restart": "ctrl+alt+r",
    "quit": "ctrl+alt+q",
    "cards_up": "ctrl+alt+u",
    "cards_down": "ctrl+alt+n",
    # Ctrl+Alt+arrows rotate the screen on some Intel drivers; J/K always work
    "code_page_up": ["ctrl+alt+up", "ctrl+alt+k"],
    "code_page_down": ["ctrl+alt+down", "ctrl+alt+j"],
    "code_outline_prev": "ctrl+alt+pageup",
    "code_outline_next": "ctrl+alt+pagedown",
    "code_tab_prev": "ctrl+alt+[",
    "code_tab_next": "ctrl+alt+]",
    "code_font_up": "ctrl+alt+=",
    "code_font_down": "ctrl+alt+-",
    "code_diff": "ctrl+alt+d",
    "code_live": "ctrl+alt+e",
    "code_copy": "ctrl+alt+shift+c",
}

SCREENSHOT_PROMPT = ("(The user requested screen assistance.) Their next move from the screen: "
                     "check the editor first and complete their code if they have started.")


class UIListener:
    """Dispatcher callbacks -> widgets, with streamed updates coalesced every 60 ms."""

    def __init__(self, cards: CardsWindow, code: CodePane) -> None:
        self.cards = cards
        self.code = code
        self._dirty: dict[int, Card] = {}
        self._timer = QTimer()
        self._timer.setSingleShot(True)
        self._timer.setInterval(60)
        self._timer.timeout.connect(self.flush)

    def card_added(self, card: Card) -> None:
        self.cards.add_card(card)
        self.cards.fit()

    def card_updated(self, card: Card) -> None:
        self._dirty[card.id] = card
        if not self._timer.isActive():
            self._timer.start()

    def card_removed(self, card: Card) -> None:
        self._dirty.pop(card.id, None)
        self.cards.remove_card(card)
        self.code.remove_card(card)
        self.cards.fit()
        self.code.fit()

    def flush(self) -> None:
        dirty, self._dirty = self._dirty, {}
        for card in dirty.values():
            try:  # one bad card must not swallow the other cards' updates
                self.cards.update_card(card)
                self.code.sync_card(card)
            except Exception as exc:
                log_event("ui_error", card=card.id, error=f"{type(exc).__name__}: {exc}"[:300])
        self.cards.fit()
        self.code.fit()


class OverlayApp:
    def __init__(self, args: argparse.Namespace) -> None:
        self.args = args
        self.cards = CardsWindow()
        self.code = CodePane()
        for panel in (self.cards, self.code):  # capture exclusion failed: the panel stays hidden
            panel.on_capture_failed = lambda m: self.error(m, 30)
        self._place_windows()
        prompt = build_system_prompt(args.context_file)
        # staggered restart points (20, 14, ...): workers take turns, so equal limits restarted them together
        self.workers = [ClaudeWorker(chr(ord("A") + i), system_prompt=prompt, workdir=WORKDIR, model=args.model,
                                     max_turns=max(8, 20 - 6 * i)) for i in range(args.workers)]
        self.screen = ScreenWatcher()
        transcript = Transcript()
        # the running meeting memo every card is written against (--state-model, its own process)
        self.state_worker = ClaudeWorker("S", system_prompt=STATE_PROMPT, workdir=WORKDIR, model=args.state_model,
                                         max_turns=10)
        self.state = StateKeeper(self.state_worker, transcript, self.screen)
        self.dispatcher = Dispatcher(self.workers, UIListener(self.cards, self.code), context=self.state.context,
                                     on_skip=self._on_skip)
        # placement runs in its own process so answers never wait on it. Sonnet by default: on a
        # Meet call Haiku covered part of the shared screen in 5 of 5 runs, Sonnet picked the same
        # idle panel and corner 3 of 3 times (~3.7 s, about 1 s slower)
        self.layout_worker = ClaudeWorker("L", system_prompt=LAYOUT_PROMPT, workdir=WORKDIR,
                                          model=args.layout_model, max_turns=6)
        self.last_placement = None
        self.last_grid_png = b""
        key = os.environ.get("TYPESAFE_API_KEY", "")
        self.gate = JevGate(key) if key and not args.no_jev else None
        self.director = Director(self.dispatcher, self.gate, transcript, screen=self.screen,
                                 meeting={"round": args.round} if args.round else {},
                                 pinned=self.code.pinned_card_id, on_decision=self._on_decision,
                                 state=self.state, recycle=lambda: self._spawn(self._recycle_workers()))
        session = session_log.current
        record = None if args.no_record_audio or session is None else \
            (lambda name, rate, out_rate: WavRecorder(session.artifact(name, "wav"), rate, out_rate or RECORD_RATE))
        self.listener = ListenController(self._on_question, self._on_partial, lambda e: self.error(e, 10),
                                         device=args.device, mic_device=args.mic,
                                         language=args.stt_language, keyterms=_keyterms(), record=record,
                                         on_user=None if args.no_mic else self._on_user,
                                         prefilter=self.gate is None)
        self.hotkeys = HotkeyThread(HOTKEYS, self._on_hotkey_thread)
        self.listening = False
        self._toggling = False
        self._placing = asyncio.Lock()
        self._grabbing = asyncio.Lock()
        self.click_through = True
        self._notice = ""
        self._notice_until = 0.0
        self._error = ""  # errors keep their slot for their time; info notices show beside them
        self._error_until = 0.0
        self._quit = asyncio.Event()
        self.exit_code = 0  # CLOSE_EXIT_CODE after the panel's close button: the supervisor exits too
        self.cards.close_requested.connect(self.close_pressed)
        self._loop = asyncio.get_event_loop()
        self._tasks: set[asyncio.Task] = set()
        self._status_timer = QTimer()
        self._status_timer.setInterval(500)
        self._status_timer.timeout.connect(self._refresh_status)

    def _place_windows(self) -> None:
        """Default slots until the first Ctrl+Alt+P: right edge, code to its left."""
        geo = QApplication.primaryScreen().availableGeometry()
        cards_w, code_w = 470, 640
        self.cards.set_slot((geo.right() - cards_w - 16, geo.top() + 40, cards_w, int(geo.height() * 0.78)))
        self.code.set_slot((geo.right() - cards_w - code_w - 28, geo.top() + 40, code_w,
                            int(geo.height() * 0.62)))

    async def run(self) -> None:
        for panel in (self.cards, self.code):
            panel.set_click_through(self.click_through)
        self.cards.show()
        self._status_timer.start()
        # Reference files are opt-in; no dated brief is required for a run.
        self.hotkeys.start()
        await asyncio.to_thread(self.hotkeys.ready.wait, 5)
        if self.hotkeys.failed:
            self.error("hotkeys taken by another app: " + ", ".join(self.hotkeys.failed), 15)
        # workers warm up in the background (3-10 s): listening starts now, questions and screenshots
        # queue in the dispatcher, placement waits in place()
        self._spawn(self._start_workers())
        if self.args.place_once:
            self._spawn(self._place_once())
        if self.args.demo:
            self._spawn(self._demo())
        if self.args.stdin:
            self._read_stdin()
        if self.args.listen:
            try:  # a failed start leaves the overlay up: Ctrl+Alt+L retries, Ctrl+Alt+Q quits
                await self.toggle_listen()
            except Exception as exc:
                log_event("task_error", action="startup_listen", error=f"{type(exc).__name__}: {exc}"[:300])
                self.error(f"can't listen: {exc}"[:160], 15)
        await self._quit.wait()
        self.cards.hide()  # quitting looks like quitting even if a stop below is slow
        self.code.hide()
        # each stop runs even if an earlier one fails, workers last so no claude.exe outlives a failure
        for stop in (self.listener.stop, self.screen.stop, self.gate.close if self.gate else None):
            if stop:
                try:
                    await asyncio.wait_for(stop(), 8)  # above the listener's own 5 s bound
                except Exception as exc:
                    log_event("shutdown_error", step=getattr(stop, "__qualname__", "?"),
                              error=f"{type(exc).__name__}: {exc}"[:300])
        await asyncio.gather(*(w.stop() for w in self.all_workers), return_exceptions=True)
        for task in list(self._tasks):
            task.cancel()
        self.hotkeys.stop()  # last: the hotkeys keep working while the rest shuts down

    async def _start_workers(self) -> None:
        t0 = time.monotonic()
        results = await asyncio.gather(*(w.start() for w in self.all_workers), return_exceptions=True)
        errors = [str(r) for r in results if isinstance(r, Exception)]
        if errors:
            self.error("; ".join(errors), 30)
            print("worker start failed: " + "; ".join(errors))
        print(f"workers ready in {time.monotonic() - t0:.1f}s")
        log_event("workers_ready", seconds=round(time.monotonic() - t0, 2), errors=errors)

    @property
    def all_workers(self) -> list[ClaudeWorker]:
        return [*self.workers, self.layout_worker, self.state_worker]

    # hotkeys

    def _on_hotkey_thread(self, action: str) -> None:
        self._loop.call_soon_threadsafe(self.handle, action)

    def handle(self, action: str) -> None:
        log_event("hotkey", action=action)
        if self._quit.is_set():  # shutting down: the hotkeys stay registered until the end
            return
        try:
            self._handle(action)
        except Exception as exc:
            log_event("task_error", action=action, error=f"{type(exc).__name__}: {exc}"[:300])
            self.error(f"{action}: {exc}"[:160])

    def _handle(self, action: str) -> None:
        if action == "quit":
            self._quit.set()
        elif action == "listen":
            self._spawn(self.toggle_listen())
        elif action == "screenshot":
            self._spawn(self.screenshot())
        elif action == "place":
            self._spawn(self.place())
        elif action == "click_through":
            self.click_through = not self.click_through
            for panel in (self.cards, self.code):
                panel.set_click_through(self.click_through)
        elif action == "clear":  # also a new meeting phase: memo, conversation and worker history go too
            self._spawn(self.director.new_phase("manual", "clear key"))
        elif action == "dismiss":  # the card on screen, not the newest one (they differ after a revision)
            shown = next((c for c in self.dispatcher.cards if c.id == self.cards.active_id), None)
            if shown or self.dispatcher.cards:
                self._spawn(self.dispatcher.dismiss(shown or self.dispatcher.cards[-1]))
        elif action == "restart":
            self.notice("restarting Claude workers", 4)
            for w in self.all_workers:
                self._spawn(w.restart())
        elif action in ("cards_up", "cards_down"):
            self.cards.scroll_page(-1 if action == "cards_up" else 1)
        elif action.startswith("code_"):
            self.code.act(action)

    def close_pressed(self) -> None:
        """The panel's close button: quit like Ctrl+Alt+Q, but exit with CLOSE_EXIT_CODE so a supervisor ends too."""
        log_event("hotkey", action="close_button")
        self.exit_code = CLOSE_EXIT_CODE
        self._quit.set()

    async def _recycle_workers(self) -> None:
        """A new meeting phase: card writers and the state keeper start without the old phase's conversation.
        The writers go one at a time (the other keeps answering), each at its next free moment."""
        self._spawn(self.state_worker.recycle())
        for w in self.workers:
            await w.recycle()

    async def toggle_listen(self) -> None:
        if self._toggling:  # a second press while starting/stopping would undo or repeat it
            return
        self._toggling = True
        try:
            await self._toggle_listen()
        finally:
            self._toggling = False

    async def _toggle_listen(self) -> None:
        if self.listener.active:
            await self.listener.stop()
            await self.screen.stop()
            self.listening = False
            self.cards.set_hearing("")
            self.notice("stopped listening", 3)
            return
        try:
            await self.listener.start()
        except Exception as exc:
            self.error(f"can't listen: {exc}", 15)
            return
        self.screen.start()
        if self.gate:
            self._spawn(self.gate.warm())
        self.listening = True
        mic = f" + mic {self.listener.mic_label}" if self.listener.mic_label else ""
        self.notice(f"listening to {self.listener.device_label}{mic}", 5)

    def _on_partial(self, text: str) -> None:
        self.cards.set_hearing(text)
        if text:  # an empty partial only clears the label; it must not extend a hold
            self.director.speaker_active()

    def _on_question(self, text: str, stt_delay: float) -> None:
        self.cards.set_hearing("")
        self.state.heard("speaker", text)
        self._spawn(self.director.speaker_said(text, uid=self.listener.last_uid or None))

    def _on_user(self, text: str) -> None:
        self.state.heard("user", text)
        self.director.user_said(text)

    def _on_skip(self, card) -> None:
        if card.question.startswith(SCREENSHOT_PROMPT[:40]):  # a Back press with nothing to answer: say so
            self.notice("no answer for this screen (SKIP)", 4)

    def _on_decision(self, d) -> None:
        if d.verdict:
            self.code.set_mode(d.verdict.mode, d.verdict.kind)
        if d.action in ("ignore", "hold"):
            self.notice(f"{d.action}: {d.text[:60]}", 3)

    async def _grab_hidden(self):
        """Grab the screen without the overlay. Capture-excluded windows are already absent;
        otherwise hide them for ~150 ms. One grab at a time: a second press waits, so it never
        judges visibility or captures while the first has the panels hidden."""
        async with self._grabbing:
            if all(p.capture_excluded() for p in (self.cards, self.code) if p.isVisible()):
                return await asyncio.to_thread(grab_monitor_image)
            code_visible = self.code.isVisible()
            self.cards.hide()
            self.code.hide()
            try:
                await asyncio.sleep(0.15)
                return await asyncio.to_thread(grab_monitor_image)
            finally:
                self.cards.show()
                if code_visible:
                    self.code.show()

    async def screenshot(self) -> None:
        img = await self._grab_hidden()
        if img is None:  # no monitor to capture: still ask, from the conversation alone
            self.notice("screen unavailable; asking without image", 4)
            self.state.screenshot_pressed()
            await self.dispatcher.ask(SCREENSHOT_PROMPT, [])
            return
        png = await asyncio.to_thread(png_bytes, img)
        if session_log.current:
            path = session_log.current.artifact("shot", "png")
            await asyncio.to_thread(path.write_bytes, png)
            log_event("screenshot", file=path.name, kb=len(png) // 1024, size=img.size)
        self.notice(f"screenshot sent ({len(png) // 1024} KB)", 4)
        self._spawn(self.place(img))  # re-fit around the new screen too
        self.state.screenshot_pressed()
        await self.dispatcher.ask(SCREENSHOT_PROMPT, [png])

    async def place(self, img=None) -> None:
        """One placement at a time: a second press would abort the first and both would move the windows."""
        if self._placing.locked():
            log_event("placement_skipped", reason="already placing")
            return
        async with self._placing:
            await self._place(img)

    async def _place(self, img=None) -> None:
        """Ask the layout model where the user needn't read, type or click; move both windows there.
        Each placement is logged and drawn to logs\\placement.png (cells thin, actual frames thick)."""
        pointer = QCursor.pos()
        screen = QGuiApplication.screenAt(pointer) or QGuiApplication.primaryScreen()
        fg = foreground()  # the window being worked in, before anything else takes focus
        if img is None:
            img = await self._grab_hidden()
            if img is None:
                self.notice("placement skipped: screen unavailable", 4)
                return
        geo = screen.geometry()
        rect = (geo.x(), geo.y(), geo.width(), geo.height())
        dpr = screen.devicePixelRatio()  # foreground() rects are physical pixels, Qt's are logical
        l, t, r, b = (int(v / dpr) for v in fg.rect)
        window = cells_of((l, t, r - l, b - t), rect) if fg.title else None
        zone = work_zone((pointer.x(), pointer.y()), rect)
        hint = work_hint(fg.app, fg.title, window, cells_of((pointer.x(), pointer.y(), 1, 1), rect))
        t0 = time.monotonic()
        self.notice("placing...", 10)
        grid = await asyncio.to_thread(draw_grid, img)
        self.last_grid_png = await asyncio.to_thread(png_bytes, grid)
        if not await self.layout_worker.wait_ready(30):
            self.error("placement skipped: layout worker still starting", 10)
            print("placement skipped: layout worker not ready after 30 s")
            return
        try:
            placement = keep_clear(await propose(self.layout_worker, self.last_grid_png, hint), zone)
        except Exception as exc:
            self.error(f"placement failed: {exc}", 10)
            print(f"placement failed: {exc}")
            return
        avail = screen.availableGeometry()  # the grid covers the taskbar too; windows stay above it
        area = (avail.x(), avail.y(), avail.width(), avail.height())
        self.cards.set_slot(inside(to_rect(placement.cards, rect), area))
        self.code.set_slot(inside(to_rect(placement.code, rect), area))
        overlap = " (overlaps cards: no free space)" if placement.code.overlaps(placement.cards) else ""
        summary = (f"cards {placement.cards.label()}, code {placement.code.label()}{overlap} · {placement.reason}")
        self.notice(f"placed in {time.monotonic() - t0:.1f}s: {summary}", 12)
        self.last_placement = placement
        frames = {name: (g.x(), g.y(), g.width(), g.height())
                  for name, p in (("cards", self.cards), ("code", self.code)) for g in [p.geometry()]}
        print(f"placement: {summary} · {placement.covers} · hint: {hint} · kept clear {zone and zone.label()} · "
              f"screen {rect} · frames {frames}")
        LOGS.mkdir(exist_ok=True)
        shot = await asyncio.to_thread(annotate, grid, placement, frames, rect)
        await asyncio.to_thread(shot.save, LOGS / "placement.png")
        drawn = session_log.current.artifact("place", "png") if session_log.current else None
        if drawn:
            await asyncio.to_thread(shot.save, drawn)
        log_event("placement", cards=placement.cards.label(), code=placement.code.label(), reason=placement.reason,
                  covers=placement.covers, hint=hint, kept_clear=zone and zone.label(), frames=frames,
                  seconds=round(time.monotonic() - t0, 2), file=drawn.name if drawn else None)

    # status line

    def notice(self, text: str, seconds: float, error: bool = False) -> None:
        log_event("notice", text=text, error=error)  # errors only shown on screen for seconds are kept here
        if error:
            self._error, self._error_until = text, time.monotonic() + seconds
        else:
            self._notice, self._notice_until = text, time.monotonic() + seconds
        self._refresh_status()

    def error(self, text: str, seconds: float = 10) -> None:
        self.notice(text, seconds, error=True)

    def _refresh_status(self) -> None:
        parts = [self._listen_status(),
                 "workers " + " ".join(f"{w.name}:{w.status}" for w in self.all_workers),
                 "click-through" if self.click_through else "mouse on (Ctrl+Alt+T)"]
        if self.gate:
            parts.append(f"jev {self.gate.calls} calls ${self.gate.cost_usd:.4f}"
                         + (f" ({self.gate.failures} failed)" if self.gate.failures else ""))
        if self.code.collapsed and self.code.views:
            parts.append("code pane hidden (call)")
        now = time.monotonic()
        if self._error and now < self._error_until:
            parts.append(self._error)
        if self._notice and now < self._notice_until:
            parts.append(self._notice)
        self.cards.status.setText("  ·  ".join(parts))

    def _listen_status(self) -> str:
        """Listening as it is, not as toggled: a refused key or a crashed task ends part of the pipeline."""
        if not self.listening:
            return "○ not listening"
        ended = self.listener.ended
        if not ended:
            return "● listening"
        head = "○ listening off" if self.listener.speaker_off else "● listening"
        return f"{head} ({', '.join(dict.fromkeys(ended))} stopped)"

    # input sources until STT exists

    async def _place_once(self) -> None:
        await self.place()
        print(f"placement: {self.last_placement}")
        print(f"status: {self.cards.status.text()}")
        if self.args.snapshot:
            out = Path(self.args.snapshot)
            out.mkdir(parents=True, exist_ok=True)
            (out / "grid.png").write_bytes(self.last_grid_png)
            self.code.show()  # show the code slot even with no code, to see where it went
            await asyncio.sleep(0.5)
            self._save_snapshots(out)
        self._quit.set()

    async def _demo(self) -> None:
        try:
            t0 = time.monotonic()
            for at, question in SCRIPT:
                await asyncio.sleep(max(0.0, at - (time.monotonic() - t0)))
                await self.dispatcher.ask(question)
            while self.dispatcher.busy:
                await asyncio.sleep(0.2)
            if self.args.snapshot:
                await asyncio.sleep(0.5)
                self._save_snapshots(Path(self.args.snapshot))
        finally:
            self._quit.set()  # the run ends with the demo, however it ends

    def _save_snapshots(self, out: Path) -> None:
        import mss
        import mss.tools
        out.mkdir(parents=True, exist_ok=True)
        self.cards.grab().save(str(out / "cards.png"))
        if self.code.isVisible():
            self.code.grab().save(str(out / "code.png"))
        with mss.MSS() as sct:
            shot = sct.grab(sct.monitors[1])
            mss.tools.to_png(shot.rgb, shot.size, output=str(out / "screen.png"))
        print(f"snapshots saved to {out}")

    def _read_stdin(self) -> None:
        def reader() -> None:
            for line in sys.stdin:
                if line.strip():
                    self._loop.call_soon_threadsafe(lambda q=line: self._spawn(self.dispatcher.ask(q)))

        threading.Thread(target=reader, daemon=True).start()

    def _spawn(self, coro) -> None:
        task = asyncio.ensure_future(coro)
        self._tasks.add(task)
        task.add_done_callback(self._task_done)

    def _task_done(self, task: asyncio.Task) -> None:
        """Background errors (a lost question, a failed screenshot) used to vanish."""
        self._tasks.discard(task)
        if task.cancelled() or task.exception() is None:
            return
        exc = task.exception()
        detail = "".join(traceback.format_exception(type(exc), exc, exc.__traceback__))
        log_event("task_error", error=f"{type(exc).__name__}: {exc}", traceback=detail)
        print(detail)
        self.error(f"error: {type(exc).__name__}: {exc}"[:160], 10)


def _todays(prefix: str, ext: str) -> Path | None:
    """Find a local data file named <prefix>-YYYY-MM-DD[-anything].<ext> for today."""
    matches = sorted(WORKDIR.glob(f"{prefix}-{time.strftime('%Y-%m-%d')}*.{ext}"))
    return matches[-1] if matches else None


def _read_terms(path: Path | None) -> list[str]:
    return [t.strip() for t in path.read_text(encoding="utf-8").splitlines() if t.strip()] \
        if path and path.exists() else []


def _keyterms() -> list[str]:
    """Load local and dated recognition vocabulary, followed by general terms, capped at 100."""
    extra = [*_read_terms(WORKDIR / "keyterms.txt"), *_read_terms(_todays("keyterms", "txt"))]
    seen, out = set(), []
    for term in [*extra, *MEETING_KEYTERMS]:
        if term.lower() not in seen:
            seen.add(term.lower())
            out.append(term)
    return out[:100]


def _git_sha() -> str:
    try:
        return subprocess.run(["git", "rev-parse", "--short", "HEAD"], cwd=ROOT, capture_output=True, text=True,
                              timeout=3, creationflags=subprocess.CREATE_NO_WINDOW).stdout.strip()
    except (OSError, subprocess.SubprocessError):
        return ""


def build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser()
    ap.add_argument("--demo", action="store_true")
    ap.add_argument("--stdin", action="store_true")
    ap.add_argument("--snapshot", metavar="DIR")
    ap.add_argument("--place-once", action="store_true")
    ap.add_argument("--listen", action="store_true")
    ap.add_argument("--device", help="loopback device name substring (default: default output)")
    ap.add_argument("--mic", help="microphone name substring (default: default input)")
    ap.add_argument("--no-mic", action="store_true", help="don't capture your own speech")
    ap.add_argument("--no-jev", action="store_true", help="use the heuristic gates instead of Jev")
    ap.add_argument("--round", help="meeting round for the gate's context, e.g. 'coding' or 'behavioural'")
    ap.add_argument("--workers", type=int, default=2)
    ap.add_argument("--context-file", type=Path, help="optional reference text to send to the answer model")
    ap.add_argument("--model", default=WRITER_MODEL, help="model that writes the cards")
    ap.add_argument("--layout-model", default=LAYOUT_MODEL, help="model that picks where the windows go")
    ap.add_argument("--state-model", default=STATE_MODEL, help="model that keeps the running meeting memo")
    ap.add_argument("--stt-language", default="en-IN",
                    help="Deepgram language: en-IN for Indian-accented speakers, en for general")
    ap.add_argument("--no-record-audio", action="store_true",
                    help="don't keep speaker/user WAVs in the session folder")
    return ap


def main() -> None:
    log_to_file_without_console("copilot")
    args = build_parser().parse_args()
    load_dotenv(ROOT / ".env")
    session = session_log.start()
    log_event("app_ready", args=vars(args), session=session.id, git=_git_sha())

    app = QApplication(sys.argv)
    app.setQuitOnLastWindowClosed(False)
    loop = qasync.QEventLoop(app)
    asyncio.set_event_loop(loop)
    overlay = OverlayApp(args)
    with loop:
        loop.run_until_complete(overlay.run())
    if overlay.exit_code:
        sys.exit(overlay.exit_code)


if __name__ == "__main__":
    main()
