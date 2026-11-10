"""ClaudeWorker against a fake claude.exe: a scripted process whose stdout we feed stream-json lines."""

import asyncio
import json

import pytest

from copilot.llm import worker as worker_mod
from copilot.llm.protocol import MessageStop, TextDelta, TurnResult, WorkerError, parse_event
from copilot.llm.worker import ClaudeWorker, WorkerStartError


def delta(text):
    return {"type": "stream_event", "event": {"type": "content_block_delta",
                                              "delta": {"type": "text_delta", "text": text}}}


STOP = {"type": "stream_event", "event": {"type": "message_stop"}}


def result(ok=True, reason="completed", error=""):
    ev = {"type": "result", "subtype": "success" if ok else "error", "is_error": not ok,
          "terminal_reason": reason}
    if error:
        ev["result"] = error
    return ev


class FakeStdin:
    def __init__(self, proc):
        self.proc = proc

    def write(self, line: bytes) -> None:
        if self.proc.returncode is not None:
            return
        msg = json.loads(line)
        self.proc.received.append(msg)
        self.proc.cli.on_message(self.proc, msg)

    async def drain(self) -> None:
        pass

    def close(self) -> None:  # the real CLI exits cleanly when stdin closes
        self.proc.exit(0)


class FakeProc:
    def __init__(self, cli):
        self.cli = cli
        self.returncode = None
        self.received: list[dict] = []
        self.stdout = asyncio.StreamReader()
        self.stdin = FakeStdin(self)
        self._exited = asyncio.Event()

    def emit(self, obj) -> None:
        if self.returncode is None:
            self.stdout.feed_data(((obj if isinstance(obj, str) else json.dumps(obj)) + "\n").encode())

    def exit(self, code: int) -> None:
        if self.returncode is None:
            self.returncode = code
            self.stdout.feed_eof()
            self._exited.set()

    def kill(self) -> None:
        if self.returncode is not None:
            raise ProcessLookupError
        self.exit(1)

    async def wait(self) -> int:
        await self._exited.wait()
        return self.returncode

    def user_texts(self) -> list[str]:
        return [m["message"]["content"][-1]["text"] for m in self.received if m["type"] == "user"]


class FakeCLI:
    """Stands in for asyncio.create_subprocess_exec; answers the warm-up unless told not to."""

    def __init__(self):
        self.procs: list[FakeProc] = []
        self.warm = True
        self.warm_error = ""
        self.gate: asyncio.Event | None = None  # hold the spawn until set
        self.spawn_error: Exception | None = None
        self.fail_spawns = 0  # this many spawns fail first (a flaky cold start)

    async def exec(self, *cmd, **kw):
        if self.spawn_error:
            raise self.spawn_error
        if self.fail_spawns:
            self.fail_spawns -= 1
            raise OSError("cold start failed")
        if self.gate:
            await self.gate.wait()
        proc = FakeProc(self)
        self.procs.append(proc)
        return proc

    def on_message(self, proc, msg) -> None:
        if msg["type"] == "user" and msg["message"]["content"][-1]["text"] == "Reply OK.":
            if self.warm_error:
                asyncio.get_running_loop().call_soon(proc.emit, result(False, "error", self.warm_error))
            elif self.warm:
                asyncio.get_running_loop().call_soon(proc.emit, result())

    @property
    def live(self) -> list[FakeProc]:
        return [p for p in self.procs if p.returncode is None]


@pytest.fixture
def cli(monkeypatch, tmp_path):
    fake = FakeCLI()
    monkeypatch.setattr(asyncio, "create_subprocess_exec", fake.exec)
    monkeypatch.setattr(worker_mod, "_START_RETRY_S", 0.0)  # failed starts retry at once in tests
    return fake


def make(tmp_path, **kw) -> ClaudeWorker:
    return ClaudeWorker("A", system_prompt="sys", workdir=tmp_path, claude_path="claude.exe", **kw)


def run(coro):
    asyncio.run(asyncio.wait_for(coro, 10))


def test_cli_runs_outside_source_tree_and_cleans_prompt_file(cli, tmp_path, monkeypatch):
    calls = []

    async def capture(*cmd, **kw):
        calls.append((cmd, kw))
        return await cli.exec(*cmd, **kw)

    monkeypatch.setattr(asyncio, "create_subprocess_exec", capture)

    async def go():
        from pathlib import Path
        worker = ClaudeWorker(
            "A", system_prompt="x" * 25000, workdir=tmp_path, claude_path="claude.exe")
        await worker.start()
        cmd, kw = calls[0]
        runtime = Path(kw["cwd"])
        assert runtime != tmp_path and not runtime.is_relative_to(tmp_path)
        assert "--safe-mode" in cmd and "--no-session-persistence" in cmd
        prompt_file = Path(cmd[cmd.index("--system-prompt-file") + 1])
        assert prompt_file.parent == runtime and prompt_file.read_text() == "x" * 25000
        await worker.stop()
        assert not runtime.exists()

    run(go())


async def until(cond, timeout=3.0):
    for _ in range(int(timeout / 0.01)):
        if cond():
            return
        await asyncio.sleep(0.01)
    raise AssertionError("condition not reached")


async def collect(turn):
    return [ev async for ev in turn]


def test_turn_streams_and_frees(cli, tmp_path):
    async def go():
        w = make(tmp_path)
        freed = []
        w.on_free = freed.append
        await w.start()
        assert w.status == "ready" and freed == [w]
        turn = await w.send("Q1")
        assert w.status == "busy"
        p = cli.procs[0]
        for obj in (delta("Hi"), STOP, result()):
            p.emit(obj)
        evs = await collect(turn)
        assert evs == [TextDelta("Hi"), MessageStop(), TurnResult(True, "completed")]
        assert w.status == "ready" and freed == [w, w]
        await w.stop()
        assert not cli.live
    run(go())


def test_parse_event_ignores_malformed_lines():
    for line in ("[1, 2]", "null", '"x"', '{"type": "stream_event", "event": null}',
                 '{"type": "stream_event", "event": {"type": "content_block_delta", "delta": null}}'):
        assert parse_event(line) is None
    no_text = '{"type": "stream_event", "event": {"type": "content_block_delta", "delta": {"type": "text_delta"}}}'
    assert parse_event(no_text) == TextDelta("")


def test_bad_lines_and_raising_on_free_do_not_kill_reader(cli, tmp_path):  # V24
    async def go():
        w = make(tmp_path)
        await w.start()

        def boom(_w):
            raise RuntimeError("listener bug")
        w.on_free = boom
        p = cli.procs[0]
        turn = await w.send("Q1")
        for obj in ("[1]", "not json", '{"type": "stream_event", "event": null}', delta("ok"), result()):
            p.emit(obj)
        evs = await collect(turn)
        assert evs[-1] == TurnResult(True, "completed")
        turn2 = await w.send("Q2")  # the reader survived the raising on_free
        p.emit(result())
        assert (await collect(turn2))[-1].ok
        await w.stop()
    run(go())


def test_reader_failure_fails_turns_and_restarts(cli, tmp_path):  # V24
    async def go():
        w = make(tmp_path)
        await w.start()
        p = cli.procs[0]
        turn = await w.send("Q1")

        async def broken():
            raise RuntimeError("pipe gone")
        p.stdout.readline = broken
        p.emit(delta("x"))  # completes the readline in flight; the next one raises
        evs = await collect(turn)
        assert isinstance(evs[-1], WorkerError)
        await until(lambda: len(cli.procs) == 2 and w.is_free)
        assert p.returncode is not None
        await w.stop()
    run(go())


def test_idle_turn_fails_and_worker_restarts(cli, tmp_path, monkeypatch):  # V15, V14 resync
    monkeypatch.setattr(worker_mod, "_IDLE_TIMEOUT", 0.3)
    monkeypatch.setattr(worker_mod, "_WATCH_TICK", 0.05)

    async def go():
        w = make(tmp_path)
        await w.start()
        p = cli.procs[0]
        t1 = await w.send("Q1")
        t2 = await w.send("Q2", priority="now")
        p.emit(result(False, "aborted_streaming", "aborted"))  # Q2's result never comes
        assert (await collect(t1))[-1].reason == "aborted_streaming"
        evs = await collect(t2)
        assert isinstance(evs[-1], WorkerError) and "no reply" in evs[-1].message
        assert p.returncode is not None
        await until(lambda: len(cli.procs) == 2 and w.status == "ready")
        await w.stop()
    run(go())


def test_warmup_timeout_sets_error_and_kills(cli, tmp_path, monkeypatch):  # V15, V53
    monkeypatch.setattr(worker_mod, "_WARMUP_TIMEOUT", 0.2)
    cli.warm = False

    async def go():
        w = make(tmp_path)
        with pytest.raises(WorkerStartError):
            await w.start()
        assert w.status.startswith("error: warm-up")
        assert not cli.live
    run(go())


def test_failed_warmup_result_kills_process(cli, tmp_path):  # V53
    cli.warm_error = "OAuth token has expired"

    async def go():
        w = make(tmp_path)
        with pytest.raises(WorkerStartError):
            await w.start()
        assert w.status == "error: OAuth token has expired"
        assert not cli.live
    run(go())


def test_spawn_failure_sets_error_status(cli, tmp_path):  # V53
    async def go():
        w = make(tmp_path)
        await w.start()
        cli.spawn_error = OSError("claude.exe missing")
        with pytest.raises(WorkerStartError):
            await w.restart()
        assert w.status.startswith("error: can't start claude")
        assert not cli.live
    run(go())


def test_double_restart_spawns_once(cli, tmp_path):  # V22
    async def go():
        w = make(tmp_path)
        await w.start()
        await asyncio.gather(w.restart(), w.restart())
        assert len(cli.procs) == 2 and len(cli.live) == 1
        assert w.generation == 2 and w.status == "ready"
        await w.stop()
        assert not cli.live
    run(go())


def test_restart_during_initial_warmup_wins_quietly(cli, tmp_path):  # V22
    cli.warm = False

    async def go():
        w = make(tmp_path)
        start = asyncio.create_task(w.start())
        await until(lambda: cli.procs)
        cli.warm = True
        await w.restart()
        await start  # joins the restart instead of reporting the killed warm-up
        assert len(cli.live) == 1 and w.status == "ready"
        await w.stop()
    run(go())


def test_stop_during_spawn_kills_new_process(cli, tmp_path):  # V26
    async def go():
        w = make(tmp_path)
        cli.gate = asyncio.Event()
        start = asyncio.create_task(w.start())
        await asyncio.sleep(0.05)
        await w.stop()
        cli.gate.set()
        with pytest.raises(WorkerStartError):
            await start
        assert cli.procs and not cli.live
    run(go())


def test_stop_during_restart_leaves_nothing_alive(cli, tmp_path):  # V26
    async def go():
        w = make(tmp_path)
        await w.start()
        cli.gate = asyncio.Event()
        restart = asyncio.create_task(w.restart())
        await asyncio.sleep(0.05)
        stop = asyncio.create_task(w.stop())
        await asyncio.sleep(0.05)
        cli.gate.set()
        await stop
        await asyncio.gather(restart, return_exceptions=True)
        assert not cli.live
    run(go())


def test_turn_error_shows_in_status_until_next_success(cli, tmp_path):  # V10
    async def go():
        w = make(tmp_path)
        await w.start()
        p = cli.procs[0]
        t = await w.send("Q1")
        p.emit(result(False, "error", "Claude AI usage limit reached"))
        await collect(t)
        assert w.status == "error: Claude AI usage limit reached"
        t = await w.send("Q2")
        p.emit(result())
        await collect(t)
        assert w.status == "ready"
        # an aborted turn (priority "now") is not an error
        t1 = await w.send("Q3")
        t2 = await w.send("Q4", priority="now")
        p.emit(result(False, "aborted_streaming", "aborted"))
        p.emit(result())
        await collect(t1), await collect(t2)
        assert w.status == "ready"
        await w.stop()
    run(go())


def test_interrupt_marks_running_and_newest_turn(cli, tmp_path):  # V47
    async def go():
        w = make(tmp_path)
        await w.start()
        old = await w.send("Q1")
        old.cancel_requested = False
        new = await w.send("Q2", priority="now")
        old.cancel_requested = False
        await w.interrupt()
        # the head (running) turn and the newest are both marked: an interrupted turn's
        # aborted result must not read as a turn error
        assert new.cancel_requested and old.cancel_requested
        assert cli.procs[0].received[-1]["type"] == "control_request"
        await w.stop()
    run(go())


def test_interrupt_marks_stacked_plain_sends(cli, tmp_path):
    async def go():
        w = make(tmp_path)
        await w.start()
        first = await w.send("Q1")
        second = await w.send("Q2")  # plain sends stack: the CLI is still running Q1
        await w.interrupt()
        assert first.cancel_requested and second.cancel_requested
        assert cli.procs[0].received[-1]["type"] == "control_request"
        await w.stop()
    run(go())


def test_max_turns_restart_not_skipped_with_two_pending(cli, tmp_path):  # V69
    async def go():
        w = make(tmp_path, max_turns=1)
        await w.start()
        p = cli.procs[0]
        t1 = await w.send("Q1")
        t2 = await w.send("Q2", priority="now")
        p.emit(result(False, "aborted_streaming"))
        await collect(t1)
        # max_turns reached with Q2 still pending: no new sends, no restart until Q2 ends
        assert not w.is_ready and len(cli.procs) == 1 and w.status == "busy"
        with pytest.raises(RuntimeError):
            await w.send("Q3")
        p.emit(result())
        await collect(t2)
        await until(lambda: len(cli.procs) == 2 and w.status == "ready")
        assert p.returncode is not None
        await w.stop()
    run(go())


def exit_rows(monkeypatch):
    rows = []
    monkeypatch.setattr(worker_mod, "log_event", lambda kind, **f: rows.append(f) if kind == "worker_exit" else None)
    return rows


def test_planned_restarts_are_logged_as_expected_exits(cli, tmp_path, monkeypatch):   # retro fix 6
    rows = exit_rows(monkeypatch)

    async def go():
        w = make(tmp_path)
        await w.start()
        await w.restart()                                  # Ctrl+Alt+R / a planned recycle
        assert [r["expected"] for r in rows] == [True]
        cli.procs[-1].exit(1)                              # the CLI dies on its own
        await until(lambda: len(cli.procs) == 3 and w.status == "ready")
        assert [r["expected"] for r in rows] == [True, False]
        await w.stop()
    run(go())


def test_stall_kill_is_an_expected_exit(cli, tmp_path, monkeypatch):               # retro fix 6
    rows = exit_rows(monkeypatch)
    monkeypatch.setattr(worker_mod, "_IDLE_TIMEOUT", 0.3)
    monkeypatch.setattr(worker_mod, "_WATCH_TICK", 0.05)

    async def go():
        w = make(tmp_path)
        await w.start()
        turn = await w.send("Q1")                          # never answered
        assert isinstance(( await collect(turn))[-1], WorkerError)
        await until(lambda: len(cli.procs) == 2 and w.status == "ready")
        assert [r["expected"] for r in rows] == [True]
        await w.stop()
    run(go())


def test_desync_log_skips_requested_aborts(cli, tmp_path, monkeypatch):
    rows = []
    monkeypatch.setattr(worker_mod, "log_event", lambda kind, **f: rows.append(f) if kind == "worker_desync" else None)

    async def go():
        w = make(tmp_path)
        await w.start()
        p = cli.procs[0]
        t1 = await w.send("Q1")
        t2 = await w.send("Q2", priority="now")            # aborts Q1: its bare result is expected
        p.emit(result(False, "aborted_streaming"))
        await collect(t1)
        assert rows == []
        p.emit(result())                                  # Q2 streamed nothing and was not cancelled
        await collect(t2)
        assert len(rows) == 1 and rows[0]["reason"] == "completed"
        await w.stop()
    run(go())


def test_recycle_waits_for_the_pending_turn_then_starts_fresh(cli, tmp_path):
    async def go():
        w = make(tmp_path)
        await w.start()
        p = cli.procs[0]
        turn = await w.send("Q1")
        w.recycle_when_free()
        assert len(cli.procs) == 1 and w.is_ready           # still answering: not cut, still accepts sends
        p.emit(delta("A1"))
        p.emit(STOP)
        p.emit(result())
        assert [type(e) for e in await collect(turn)][-1] is TurnResult
        await until(lambda: len(cli.procs) == 2 and w.status == "ready")
        assert w.generation == 2 and p.returncode is not None
        # idle: recycles at once, and recycle() returns once the new process is ready
        assert await w.recycle(timeout=3) and w.generation == 3 and len(cli.procs) == 3
        await w.stop()
    run(go())


def test_failed_start_is_retried(cli, tmp_path):  # a slow or failed cold start must not leave the worker dead
    w = make(tmp_path)
    cli.fail_spawns = 1
    run(w.start())
    assert w.is_ready and len(cli.procs) == 1
