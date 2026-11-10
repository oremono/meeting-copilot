import json

from copilot import supervisor
from copilot.session_log import SessionLog
from copilot.ui.hotkeys import HotkeyThread, key_events, parse, taken

LSHIFT, RSHIFT, CTRL, ALT, SHIFT = 0xA0, 0xA1, 0x11, 0x12, 0x10
UP = 0x2


def test_held_shift_is_lifted_so_a_mouse_combo_never_becomes_the_kill_switch():
    mods, vk = parse("ctrl+alt+k")
    assert key_events(mods, vk, []) == [(CTRL, 0), (ALT, 0), (vk, 0), (vk, UP), (ALT, UP), (CTRL, UP)]
    assert key_events(mods, vk, [LSHIFT, RSHIFT]) == [
        (LSHIFT, UP), (RSHIFT, UP), (CTRL, 0), (ALT, 0), (vk, 0), (vk, UP), (ALT, UP), (CTRL, UP),
        (LSHIFT, 0), (RSHIFT, 0)]  # pressed again after: the user is still holding it
    mods, vk = parse("ctrl+alt+shift+k")  # a combo that wants Shift keeps it
    assert key_events(mods, vk, [LSHIFT])[0] == (CTRL, 0)


def test_taken_sees_a_combo_another_thread_holds():
    spec = "ctrl+alt+shift+f24"  # nobody uses this
    assert not taken(spec)
    t = HotkeyThread({"x": spec}, lambda _: None)
    t.start()
    t.ready.wait(5)
    try:
        assert not t.failed
        assert taken(spec)
    finally:
        t.stop()
        t.join(5)
    assert not taken(spec)


class _Proc:
    def __init__(self, code):
        self.code = code

    def poll(self):
        return self.code


def _job(tmp_path, code, ran_s, monkeypatch):
    app = supervisor.AppJob(["--listen"])
    app.session = SessionLog("s", root=tmp_path)
    app._job, app._proc = 1, _Proc(code)  # a fake handle: CloseHandle is stubbed below
    app._started = supervisor.time.monotonic() - ran_s
    monkeypatch.setattr(supervisor._kernel32, "CloseHandle", lambda h: True)
    starts = []
    monkeypatch.setattr(app, "start", lambda cause="launch": starts.append(cause))
    return app, starts


def test_native_crash_restarts_the_app(tmp_path, monkeypatch):
    app, starts = _job(tmp_path, 0xC0000005, 60, monkeypatch)
    code = app.exit_code()
    assert code == 0xC0000005
    app.ended(code)
    assert starts == ["auto-restart after crash"]
    assert app._job is None and app.exit_code() is None
    row = json.loads((tmp_path / "s" / "events.jsonl").read_text(encoding="utf-8").splitlines()[-1])
    assert row["kind"] == "app_exit" and row["src"] == "supervisor" and row["restart"] is True


def test_quit_or_python_error_or_early_crash_is_not_restarted(tmp_path, monkeypatch):
    for code, ran in ((0, 60), (1, 60), (2, 60), (0xC0000005, 2)):
        app, starts = _job(tmp_path, code, ran, monkeypatch)
        app.ended(app.exit_code())
        assert starts == [] and app._job is None, (code, ran)


def test_close_button_exit_ends_the_supervisor_but_other_clean_exits_do_not(tmp_path, monkeypatch):  # retro fix 7
    from copilot.exit_codes import CLOSE_EXIT_CODE
    app, starts = _job(tmp_path, CLOSE_EXIT_CODE, 60, monkeypatch)
    assert app.closed is False
    assert app.poll() is True and starts == [] and app._job is None
    assert app.closed is True                             # a toggle must not resurrect it
    row = json.loads((tmp_path / "s" / "events.jsonl").read_text(encoding="utf-8").splitlines()[-1])
    assert row["kind"] == "app_exit" and row["cause"] == "close button" and row["restart"] is False
    assert row["code"] == CLOSE_EXIT_CODE and row["src"] == "supervisor"
    for code in (0, 1, 2, 0xC0000005):                    # Ctrl+Alt+Q, a Python error, a crash: supervisor stays
        app, starts = _job(tmp_path, code, 60, monkeypatch)
        assert app.poll() is False and app.closed is False, code
    app, _ = _job(tmp_path, None, 60, monkeypatch)        # still running
    assert app.poll() is False and app._job is not None
    assert CLOSE_EXIT_CODE not in (0, 1, 2) and CLOSE_EXIT_CODE < 0xC0000000


def test_running_app_has_no_exit_code(tmp_path, monkeypatch):
    app, _ = _job(tmp_path, None, 5, monkeypatch)
    assert app.exit_code() is None
    app._job = None  # killed by the supervisor: not an exit of its own
    assert app.exit_code() is None


def test_supervisor_rows_survive_a_failing_disk(tmp_path, monkeypatch):
    app = supervisor.AppJob([])
    app.session = SessionLog("s", root=tmp_path)

    def boom(*a, **k):
        raise OSError("disk full")

    monkeypatch.setattr(app.session, "event", boom)
    app.event("mouse_action", action="dismiss", sent=False)  # must not raise
