"""A warm `claude -p` stream-json process that answers one turn at a time.

The CLI holds a new message until the current turn's `result`, so a worker is
free only once every pending turn has its result. A message sent with
priority "now" aborts the streaming turn instead of waiting.
"""

import asyncio
import collections
import os
import shutil
import subprocess
import tempfile
import time
from collections.abc import Callable
from pathlib import Path

from ..session_log import log_event
from .protocol import Event, MessageStop, TextDelta, TurnResult, WorkerError, interrupt_request, \
    parse_event, user_message

# Windows caps a command line at 32,767 chars; past this the prompt goes in a file.
_MAX_INLINE_PROMPT = 24_000
_STDOUT_LIMIT = 16 * 1024 * 1024
# A turn with pending work and no event for this long is treated as a stalled CLI: its turns fail
# and the process restarts. Normal answers stream a delta at least every few seconds.
_IDLE_TIMEOUT = 45.0
_WATCH_TICK = 5.0  # how often the reader re-checks the idle clock when stdout is quiet
_WARMUP_TIMEOUT = 120.0
_START_RETRY_S = 5.0  # backoff step between failed start attempts (5 s, then 10 s)  # the whole "Reply OK." warm-up turn
_ERROR_CHARS = 160  # turn errors shown in the status line


def _retrieve(task: asyncio.Task) -> None:
    """Failures land in last_error (shown in the overlay status line), not an unretrieved exception."""
    if not task.cancelled():
        task.exception()


def find_claude() -> str:
    """Prefer claude.exe: the npm claude.CMD shim runs through cmd.exe, which mangles multi-line args."""
    found = shutil.which("claude")
    if not found:
        raise FileNotFoundError("claude CLI not found on PATH")
    if found.lower().endswith(".cmd"):
        exe = Path(found).parent / "node_modules" / "@anthropic-ai" / "claude-code" / "bin" / "claude.exe"
        if exe.exists():
            return str(exe)
    return found


class WorkerStartError(RuntimeError):
    pass


class WorkerNotReady(RuntimeError):
    """send() on a worker that went down (restart, recycle, crash) after the caller saw it free. Nothing was
    written, so the caller may hand the same message to another worker."""


class Turn:
    """Events for one sent message; iteration ends after its TurnResult or WorkerError."""

    def __init__(self) -> None:
        self.cancel_requested = False
        self.events_seen = 0  # events demuxed to this turn so far (desync detection)
        self._queue: asyncio.Queue[Event] = asyncio.Queue()
        self._finished = False

    def put(self, ev: Event) -> None:
        self._queue.put_nowait(ev)

    def __aiter__(self) -> "Turn":
        return self

    async def __anext__(self) -> Event:
        if self._finished:
            raise StopAsyncIteration
        ev = await self._queue.get()
        if isinstance(ev, (TurnResult, WorkerError)):
            self._finished = True
        return ev


class ClaudeWorker:
    def __init__(self, name: str, *, system_prompt: str, workdir: Path, model: str = "claude-sonnet-5-5",
                 max_turns: int = 20, claude_path: str | None = None) -> None:
        self.name = name
        self.model = model
        self.generation = 0  # bumps on every (re)start; a new generation has no conversation history
        self.on_free: Callable[["ClaudeWorker"], None] | None = None
        self._system_prompt = system_prompt
        self._workdir = workdir
        self._runtime_dir: tempfile.TemporaryDirectory | None = None
        self._max_turns = max_turns
        self._claude = claude_path or find_claude()
        self._proc: asyncio.subprocess.Process | None = None
        self._reader: asyncio.Task | None = None
        self._pending: collections.deque[Turn] = collections.deque()
        self._turns = 0
        self._ready = False
        self._stopping = False  # set by stop(); stays set so a racing restart can't spawn again
        self._restart_task: asyncio.Task | None = None
        self._restart_due = False  # max_turns reached with turns still pending: restart once they finish
        # processes we killed on purpose (restart, stall, replaced spawn): their exit is expected, not a crash
        self._planned_exits: set[asyncio.subprocess.Process] = set()
        self._life_lock = asyncio.Lock()  # one spawn + warm-up at a time
        self._last_activity = time.monotonic()
        self._warming = False  # the "Reply OK." turn has its own, longer limit
        self.last_error = ""

    @property
    def is_free(self) -> bool:
        return self._ready and not self._pending

    @property
    def is_ready(self) -> bool:
        """send() accepts a message (it may still be busy with another turn)."""
        return self._ready

    @property
    def status(self) -> str:
        if self.last_error:  # a start failure, or the last turn's auth/rate-limit/usage error
            return f"error: {self.last_error}"
        if not self._ready:
            return "busy" if self._restart_due and self._pending else "starting"
        return "busy" if self._pending else "ready"

    async def start(self) -> None:
        """Spawn and prewarm; the first turn of a new process is ~2 s slower than the rest."""
        self._stopping = False
        try:
            await self._start_retrying()
        except WorkerStartError:
            # a restart killed this warm-up (Ctrl+Alt+R during start): its result is the answer
            rt = self._restart_task
            if rt and not rt.done() and rt is not asyncio.current_task():
                await asyncio.shield(rt)
                return
            raise

    async def _start(self) -> None:
        async with self._life_lock:
            if self._stopping:
                raise WorkerStartError(f"{self.name}: stopped")
            self._ready = False
            self._restart_due = False
            # never orphan a live process: a start racing another start replaces it
            await self._kill_and_wait()
            while self._pending:  # turns of a process whose reader already returned
                self._pending.popleft().put(WorkerError("claude worker restarted"))
            t0 = time.monotonic()
            try:
                await self._spawn()
            except WorkerStartError:
                raise
            except Exception as exc:
                self._fail_start(f"can't start claude: {type(exc).__name__}: {exc}")
            turn = self._write_turn(user_message("Reply OK."))
            await self._drain()
            self._warming = True
            try:
                async with asyncio.timeout(_WARMUP_TIMEOUT):
                    async for ev in turn:
                        if isinstance(ev, WorkerError):
                            self._fail_start(ev.message)
                        if isinstance(ev, TurnResult) and not ev.ok:
                            self._fail_start(ev.error)
            except TimeoutError:
                self._fail_start(f"warm-up got no result in {int(_WARMUP_TIMEOUT)} s")
            finally:
                self._warming = False
            self.last_error = ""
            self._turns = 0
            self.generation += 1
            self._ready = True
            log_event("worker_ready", worker=self.name, model=self.model, generation=self.generation,
                      seconds=round(time.monotonic() - t0, 2))
        self._notify_free()

    def _fail_start(self, message: str) -> None:
        """A failed start leaves a clear error status and no live claude.exe behind."""
        self.last_error = message
        log_event("worker_error", worker=self.name, error=message)
        self._kill_proc(self._proc, planned=True)  # worker_error says why
        raise WorkerStartError(f"{self.name}: {message}")

    async def wait_ready(self, timeout: float) -> bool:
        """For callers that bypass the dispatcher's queue (placement): right after a start or
        restart the warm-up turn takes a few seconds, and send() refuses until it's done."""
        deadline = asyncio.get_running_loop().time() + timeout
        while not self._ready:
            if asyncio.get_running_loop().time() > deadline:
                return False
            await asyncio.sleep(0.1)
        return True

    async def send(self, text: str, images: list[bytes] = (), priority: str | None = None) -> Turn:
        if not self._ready:
            raise WorkerNotReady(f"worker {self.name} is not ready")
        if priority == "now":
            for turn in self._pending:
                turn.cancel_requested = True
        turn = self._write_turn(user_message(text, images, priority))
        await self._drain()
        return turn

    async def interrupt(self) -> None:
        if not self._pending or not self._proc:
            return
        # the CLI interrupts the turn it is running; with plain sends stacked that is the oldest
        # pending turn, with priority "now" sends it is the newest (older ones are already aborted
        # and only wait for their result) — mark both
        self._pending[0].cancel_requested = True
        self._pending[-1].cancel_requested = True
        try:
            self._proc.stdin.write(interrupt_request())
        except (BrokenPipeError, ConnectionResetError):
            log_event("worker_interrupt_error", worker=self.name, error="stdin write failed")
            return
        await self._drain()

    async def stop(self) -> None:
        self._stopping = True
        self._ready = False
        rt = self._restart_task
        proc = self._proc
        if proc and proc.returncode is None:
            proc.stdin.close()
            try:
                await asyncio.wait_for(proc.wait(), timeout=5)
            except asyncio.TimeoutError:
                self._kill_proc(proc)
        if self._reader:
            await asyncio.gather(self._reader, return_exceptions=True)
        # a restart in flight sees _stopping and spawns nothing (or kills what it just spawned)
        if rt and not rt.done() and rt is not asyncio.current_task():
            done, _ = await asyncio.wait({rt}, timeout=10)
            if not done:
                rt.cancel()
                await asyncio.gather(rt, return_exceptions=True)
        if self._proc is not proc:
            await self._kill_and_wait()
        if self._runtime_dir is not None:
            self._runtime_dir.cleanup()
            self._runtime_dir = None

    async def restart(self) -> None:
        """Kill and respawn. A restart already in progress is joined, not doubled."""
        if self._stopping:
            return
        if not self._restart_task or self._restart_task.done():
            self._restart_task = asyncio.create_task(self._restart())
            self._restart_task.add_done_callback(_retrieve)
        await asyncio.shield(self._restart_task)

    def recycle_when_free(self) -> None:
        """Fresh process (no conversation history) at the next free moment: now if idle, else once the pending
        turns have their results, so an answer in flight is never cut. Used when the meeting moves on."""
        if self._stopping:
            return
        if self._pending:
            self._restart_due = True  # _on_line restarts after the last pending result
        elif self._ready:
            self._schedule_restart()

    async def recycle(self, timeout: float = 90.0) -> bool:
        """recycle_when_free(), then wait for the new process to be ready (False on timeout or stop)."""
        generation = self.generation
        self.recycle_when_free()
        deadline = asyncio.get_running_loop().time() + timeout
        while self.generation == generation or not self._ready:
            if self._stopping or asyncio.get_running_loop().time() > deadline:
                return False
            await asyncio.sleep(0.05)
        return True

    async def _restart(self) -> None:
        self._ready = False
        self._restart_due = False
        self._kill_proc(self._proc, planned=True)  # outside the lock, so a hung warm-up holding it ends now
        if self._reader:
            await asyncio.gather(self._reader, return_exceptions=True)
        if self._stopping:
            return
        await self._start_retrying()

    async def _start_retrying(self, attempts: int = 3) -> None:
        """A cold start can be slow or fail once (a Defender scan, an auth refresh): retry with a backoff
        instead of leaving the worker dead until Ctrl+Alt+R."""
        for attempt in range(1, attempts + 1):
            try:
                await self._start()
                return
            except WorkerStartError as exc:
                if self._stopping or attempt == attempts:
                    raise
                log_event("worker_start_retry", worker=self.name, attempt=attempt, error=str(exc)[:200])
                await asyncio.sleep(_START_RETRY_S * attempt)

    # internals

    def _runtime_path(self) -> Path:
        # Keep the CLI's cwd and any prompt file outside the source tree. Even an
        # isolated CLI can include its working-directory path in request metadata.
        if self._runtime_dir is None:
            self._runtime_dir = tempfile.TemporaryDirectory(prefix="technical-assistant-")
        return Path(self._runtime_dir.name)

    def _command(self) -> list[str]:
        cmd = [
            self._claude, "-p",
            "--model", self.model,
            "--safe-mode", "--setting-sources", "", "--strict-mcp-config", "--tools", "",
            "--no-session-persistence",
            "--input-format", "stream-json", "--output-format", "stream-json",
            "--verbose", "--include-partial-messages",
        ]
        if len(self._system_prompt) <= _MAX_INLINE_PROMPT:
            cmd += ["--system-prompt", self._system_prompt]
        else:
            path = self._runtime_path() / f"system-prompt-{self.name}.md"
            path.write_text(self._system_prompt, encoding="utf-8")
            cmd += ["--system-prompt-file", str(path)]
        return cmd

    async def _spawn(self) -> None:
        runtime_path = self._runtime_path()
        env = {**os.environ, "MAX_THINKING_TOKENS": "0"}
        proc = await asyncio.create_subprocess_exec(
            *self._command(), cwd=runtime_path, env=env,
            stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL, limit=_STDOUT_LIMIT,
            creationflags=subprocess.CREATE_NO_WINDOW,  # pipes only; under pythonw a console would get a taskbar button
        )
        if self._stopping:  # stop() ran while the process was being created
            self._kill_proc(proc)
            await proc.wait()
            raise WorkerStartError(f"{self.name}: stopped")
        self._proc = proc
        self._reader = asyncio.create_task(self._read(proc))

    def _kill_proc(self, proc: asyncio.subprocess.Process | None, planned: bool = False) -> None:
        """`planned`: we chose to end it, so the reader's worker_exit row says expected (36 planned restarts
        a session used to read as crashes)."""
        if proc and proc.returncode is None:
            if planned:
                self._planned_exits.add(proc)
            try:
                proc.kill()
            except ProcessLookupError:
                pass

    async def _kill_and_wait(self) -> None:
        self._kill_proc(self._proc, planned=True)  # a start replacing a live process
        if self._reader and self._reader is not asyncio.current_task():
            await asyncio.gather(self._reader, return_exceptions=True)

    def _write_turn(self, line: bytes) -> Turn:
        turn = Turn()
        self._pending.append(turn)
        self._last_activity = time.monotonic()
        try:
            self._proc.stdin.write(line)
        except (BrokenPipeError, ConnectionResetError):
            # the just-appended turn never reached the CLI: fail it and let the caller
            # (the dispatcher's WorkerNotReady path) hand the message to another worker
            if self._pending and self._pending[-1] is turn:
                self._pending.pop().put(WorkerError("claude worker went down before the message was written"))
            raise WorkerNotReady(f"worker {self.name} is not ready")
        return turn

    async def _drain(self) -> None:
        try:
            await self._proc.stdin.drain()
        except (BrokenPipeError, ConnectionResetError):
            pass  # the reader sees EOF and fails the pending turns

    async def _read(self, proc: asyncio.subprocess.Process) -> None:
        try:
            while True:
                try:
                    raw = await asyncio.wait_for(proc.stdout.readline(), _WATCH_TICK)
                except TimeoutError:
                    raw = None
                except ValueError as exc:  # a line over _STDOUT_LIMIT; readline drops it
                    log_event("worker_bad_line", worker=self.name, error=str(exc)[:200])
                    raw = None
                if raw == b"":
                    break
                if raw:  # any line counts as alive: api retries and thinking aren't text but aren't a stall
                    self._last_activity = time.monotonic()
                    try:
                        self._on_line(raw)
                    except Exception as exc:  # one bad line or a raising callback must not end the reader
                        log_event("worker_bad_line", worker=self.name, error=f"{type(exc).__name__}: {exc}"[:300],
                                  line=raw[:300].decode("utf-8", "replace"))
                if self._pending and not self._warming and proc is self._proc and \
                        time.monotonic() - self._last_activity > _IDLE_TIMEOUT:
                    self._stall(proc)
        except Exception as exc:  # the reader is ending: fail its turns below and restart
            log_event("worker_reader_error", worker=self.name, error=f"{type(exc).__name__}: {exc}"[:300])
            self.last_error = f"reader failed: {type(exc).__name__}"
            self._kill_proc(proc)
        await proc.wait()
        planned = proc in self._planned_exits
        self._planned_exits.discard(proc)
        if proc is not self._proc:
            return
        was_ready = self._ready or self._restart_due
        self._ready = False
        self._restart_due = False
        log_event("worker_exit", worker=self.name, code=proc.returncode, pending=len(self._pending),
                  expected=self._stopping or planned)
        while self._pending:
            self._pending.popleft().put(WorkerError(f"claude exited with code {proc.returncode}"))
        if was_ready and not self._stopping:
            self._schedule_restart()

    def _on_line(self, raw: bytes) -> None:
        ev = parse_event(raw.decode("utf-8", "replace"))
        if ev is None or not self._pending:
            return
        self._last_activity = time.monotonic()
        # Positional: the CLI answers user lines one at a time, in order, one `result` each, and
        # stream-json gives no id to match an event to the line it answers. A dropped or extra
        # `result` is resynced by the idle timeout (fail all pending, restart).
        turn = self._pending[0]
        if (isinstance(ev, TurnResult) and not turn.events_seen and not self._warming
                and not turn.cancel_requested):
            # a bare result for a turn that streamed nothing is the signature of a positional
            # desync (a dropped/extra result) — legal from the CLI, so keep the turn, but flag
            # it loudly: without this the misroute festers until the 45 s idle timeout.
            # A requested abort (priority='now' resend) is expected to end bare, so skip it.
            log_event("worker_desync", worker=self.name, pending=len(self._pending),
                      reason=ev.reason, ok=ev.ok)
        turn.put(ev)
        turn.events_seen += 1
        if not isinstance(ev, TurnResult):
            return
        self._pending.popleft()
        self._turns += 1
        if ev.ok:
            self.last_error = ""
        elif not turn.cancel_requested and "abort" not in (ev.reason or "").lower():
            # auth expired, rate or usage limit: the process lives on but the status must not say "ready"
            self.last_error = " ".join(ev.error.split())[:_ERROR_CHARS] or ev.reason or "turn failed"
            log_event("worker_turn_error", worker=self.name, reason=ev.reason, error=ev.error[:300])
        if self._ready and self._turns >= self._max_turns:
            self._ready = False  # no new turns; restart once the stacked ones finish
            self._restart_due = True
        if not self._pending:
            if self._restart_due:
                self._restart_due = False
                self._schedule_restart()
            elif self._ready:
                self._notify_free()

    def _stall(self, proc: asyncio.subprocess.Process) -> None:
        message = f"no reply from claude for {int(_IDLE_TIMEOUT)} s"
        log_event("worker_stalled", worker=self.name, pending=len(self._pending), idle_s=_IDLE_TIMEOUT)
        self.last_error = message
        while self._pending:
            self._pending.popleft().put(WorkerError(message))
        self._kill_proc(proc, planned=True)  # EOF follows; the exit path restarts a ready worker (worker_stalled says why)

    def _schedule_restart(self) -> None:
        if self._stopping or (self._restart_task and not self._restart_task.done()):
            return
        log_event("worker_restart", worker=self.name, turns=self._turns, max_turns=self._max_turns)
        self._ready = False
        self._restart_task = asyncio.create_task(self._restart())
        self._restart_task.add_done_callback(_retrieve)

    def _notify_free(self) -> None:
        if self.on_free:
            try:
                self.on_free(self)
            except Exception as exc:  # a raising listener must not take the reader down with it
                log_event("worker_on_free_error", worker=self.name, error=f"{type(exc).__name__}: {exc}"[:300])


__all__ = ["ClaudeWorker", "Turn", "WorkerNotReady", "WorkerStartError", "find_claude",
           "TextDelta", "MessageStop", "TurnResult", "WorkerError"]
