import argparse
import asyncio
import io
import json

import pytest

from copilot import console, session_log


class FakeWorker:
    def __init__(self, name, *, system_prompt, workdir, model):
        self.name = name
        self.stopped = False
        self.start_error: Exception | None = None
        self.stop_error: Exception | None = None
        WORKERS.append(self)

    async def start(self):
        await asyncio.sleep(0)
        if self.start_error:
            raise self.start_error

    async def stop(self):
        self.stopped = True
        if self.stop_error:
            raise self.stop_error


class FakeDispatcher:
    busy = False
    hang = False  # ask() never returns

    def __init__(self, workers, listener):
        self.cards = []
        self.asked = []

    async def ask(self, question):
        self.asked.append(question)
        if self.hang:
            await asyncio.Event().wait()


class FakeController:
    instance = None
    questions: list[str] = []
    stop_error: Exception | None = None

    def __init__(self, on_question, on_partial, on_error, device=None, on_user=None, prefilter=True):
        self.on_question = on_question
        self.device_label = "speakers"
        self.mic_label = ""
        self.stopped = False
        FakeController.instance = self

    async def start(self):
        for q in self.questions:
            self.on_question(q, 0.1)

    async def stop(self):
        self.stopped = True
        if self.stop_error:
            raise self.stop_error


class FakeScreen:
    instance = None

    def __init__(self):
        self.started = self.stopped = False
        FakeScreen.instance = self

    def start(self):
        self.started = True

    async def stop(self):
        self.stopped = True


class FakeGate:
    instance = None
    calls = input_tokens = failures = 0
    cost_usd = 0.0

    def __init__(self, key):
        self.closed = False
        FakeGate.instance = self

    async def warm(self):
        pass

    async def close(self):
        self.closed = True


class FakeDirector:
    outcomes: dict[str, str] = {}  # question -> "fail" | "hang" | "slow"
    done: list[str] = []
    cancelled: list[str] = []

    def __init__(self, dispatcher, gate, transcript, screen=None, on_decision=None):
        pass

    def speaker_active(self):
        pass

    def user_said(self, text):
        pass

    async def speaker_said(self, text):
        outcome = self.outcomes.get(text)
        try:
            if outcome == "fail":
                await asyncio.sleep(0.01)
                raise RuntimeError("gate exploded")
            if outcome == "hang":
                await asyncio.Event().wait()
            await asyncio.sleep(0.05)
            self.done.append(text)
        except asyncio.CancelledError:
            self.cancelled.append(text)
            raise


WORKERS: list[FakeWorker] = []


@pytest.fixture(autouse=True)
def fakes(monkeypatch, tmp_path):
    # the real session_log.start(), writing under tmp_path instead of logs\sessions
    monkeypatch.setattr(session_log, "current", None)
    monkeypatch.setattr(session_log.SessionLog.__init__, "__defaults__", (None, tmp_path / "sessions"))
    monkeypatch.delenv("COPILOT_SESSION", raising=False)
    monkeypatch.delenv("COPILOT_SESSION_T0", raising=False)
    WORKERS.clear()
    FakeDispatcher.busy = FakeDispatcher.hang = False
    FakeController.instance = FakeScreen.instance = FakeGate.instance = None
    FakeController.questions = []
    FakeController.stop_error = None
    FakeDirector.outcomes = {}
    FakeDirector.done = []
    FakeDirector.cancelled = []
    monkeypatch.setattr(console, "ClaudeWorker", FakeWorker)
    monkeypatch.setattr(console, "Dispatcher", FakeDispatcher)
    monkeypatch.setattr(console, "ListenController", FakeController)
    monkeypatch.setattr(console, "ScreenWatcher", FakeScreen)
    monkeypatch.setattr(console, "JevGate", FakeGate)
    monkeypatch.setattr(console, "Director", FakeDirector)
    monkeypatch.setattr(console, "build_system_prompt", lambda path: "prompt")
    monkeypatch.setattr(console, "load_dotenv", lambda path: None)
    monkeypatch.setattr(console, "SCRIPT", [(0.0, "Explain the CAP theorem.")])
    monkeypatch.setenv("TYPESAFE_API_KEY", "test-key")


def argv(monkeypatch, *args):
    monkeypatch.setattr("sys.argv", ["console", *args])


def listen_args(**kw):
    return argparse.Namespace(**{"no_jev": False, "device": None, "no_mic": True, "speak": False, **kw})


async def cancel_after(coro, delay=0.05):
    task = asyncio.ensure_future(coro)
    await asyncio.sleep(delay)
    task.cancel()
    return task


def assert_listen_cleaned_up():
    assert FakeController.instance.stopped
    assert FakeScreen.instance.stopped
    assert FakeGate.instance.closed


def test_normal_completion_stops_every_worker(monkeypatch):
    argv(monkeypatch)
    asyncio.run(console.main())
    assert len(WORKERS) == 2 and all(w.stopped for w in WORKERS)


def events(session_dir):
    return [json.loads(ln) for ln in (session_dir / "events.jsonl").read_text(encoding="utf-8").splitlines()]


def test_console_run_writes_a_session_record(monkeypatch, tmp_path):  # CASE-01-01
    monkeypatch.setenv("COPILOT_SESSION", "drv-1")
    argv(monkeypatch, "--interactive")
    monkeypatch.setattr("sys.stdin", io.StringIO("Explain the CAP theorem.\n\n"))
    asyncio.run(console.main())
    [row] = events(tmp_path / "sessions" / "drv-1")
    assert row["kind"] == "app_ready" and row["front"] == "console" and row["session"] == "drv-1"
    assert row["args"]["interactive"] is True


def test_console_reuses_a_session_a_wrapper_started(monkeypatch, tmp_path):  # handoff\console_logged.py
    wrapper = session_log.start("wrapped")
    argv(monkeypatch)
    asyncio.run(console.main())
    assert session_log.current is wrapper
    assert [p.name for p in (tmp_path / "sessions").iterdir()] == ["wrapped"]
    assert [r["kind"] for r in events(wrapper.dir)] == ["app_ready"]


def test_session_log_failure_does_not_stop_the_console(monkeypatch, capsys):
    def broken(session_id=None):
        raise PermissionError("logs is read-only")

    monkeypatch.setattr(session_log, "start", broken)
    argv(monkeypatch)
    asyncio.run(console.main())
    assert "!! no session log: PermissionError" in capsys.readouterr().out
    assert len(WORKERS) == 2 and all(w.stopped for w in WORKERS)


def test_partial_startup_failure_stops_every_worker_and_keeps_the_error(monkeypatch):
    argv(monkeypatch, "--workers", "3")

    class Failing(FakeWorker):
        def __init__(self, name, **kw):
            super().__init__(name, **kw)
            if name == "B":
                self.start_error = RuntimeError("spawn failed")
                self.stop_error = OSError("already dead")

    monkeypatch.setattr(console, "ClaudeWorker", Failing)
    with pytest.raises(RuntimeError, match="spawn failed"):
        asyncio.run(console.main())
    assert [w.stopped for w in WORKERS] == [True, True, True]


def test_ctrl_c_in_main_still_stops_workers(monkeypatch):
    argv(monkeypatch)
    FakeDispatcher.hang = True

    async def run():
        task = await cancel_after(console.main())
        with pytest.raises(asyncio.CancelledError):
            await task

    asyncio.run(run())
    assert len(WORKERS) == 2 and all(w.stopped for w in WORKERS)


def test_ctrl_c_while_listening_drains_and_cleans_up(monkeypatch):
    async def run():
        task = await cancel_after(console.listen(FakeDispatcher([], None), console.ConsoleListener(0.0),
                                                 listen_args()))
        await task  # the idle wait treats Ctrl+C as "stop listening"

    asyncio.run(run())
    assert_listen_cleaned_up()


def test_ctrl_c_during_listen_drain_reaches_worker_cleanup(monkeypatch):
    argv(monkeypatch, "--listen")
    FakeDispatcher.busy = True  # the drain loop never finishes on its own

    async def run():
        task = await cancel_after(console.main())  # first Ctrl+C ends the idle wait
        await asyncio.sleep(0.05)
        task.cancel()  # second Ctrl+C interrupts the drain
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(task, 5)

    asyncio.run(run())
    assert_listen_cleaned_up()
    assert all(w.stopped for w in WORKERS)


def test_failed_question_cancels_the_pending_one_on_shutdown():
    FakeController.questions = ["boom", "stuck"]
    FakeDirector.outcomes = {"boom": "fail", "stuck": "hang"}

    async def run():
        task = await cancel_after(console.listen(FakeDispatcher([], None), console.ConsoleListener(0.0),
                                                 listen_args()))
        await task

    asyncio.run(run())
    assert FakeDirector.cancelled == ["stuck"]
    assert_listen_cleaned_up()


def test_failed_question_does_not_skip_the_other_or_cleanup(monkeypatch, capsys):
    FakeController.questions = ["boom", "fine"]
    FakeDirector.outcomes = {"boom": "fail", "fine": "slow"}

    class Speaker:
        async def wait(self):
            return 0

    async def fake_exec(*args, **kw):
        return Speaker()

    real_sleep = asyncio.sleep
    monkeypatch.setattr(asyncio, "create_subprocess_exec", fake_exec)
    monkeypatch.setattr(asyncio, "sleep", lambda d, *a: real_sleep(0 if d == 6 else d, *a))
    asyncio.run(console.listen(FakeDispatcher([], None), console.ConsoleListener(0.0), listen_args(speak=True)))
    assert FakeDirector.done == ["fine"]
    assert "question failed: RuntimeError: gate exploded" in capsys.readouterr().out
    assert_listen_cleaned_up()


def test_cleanup_failure_does_not_skip_remaining_stops(monkeypatch, capsys):
    argv(monkeypatch, "--listen")
    FakeController.stop_error = RuntimeError("socket wedged")

    class FailingStop(FakeWorker):
        def __init__(self, name, **kw):
            super().__init__(name, **kw)
            if name == "A":
                self.stop_error = OSError("pipe closed")

    monkeypatch.setattr(console, "ClaudeWorker", FailingStop)

    async def run():
        task = await cancel_after(console.main())
        await task

    asyncio.run(run())
    assert_listen_cleaned_up()
    assert [w.stopped for w in WORKERS] == [True, True]
    out = capsys.readouterr().out
    assert "listen cleanup failed: RuntimeError: socket wedged" in out
    assert "worker A cleanup failed: OSError: pipe closed" in out
