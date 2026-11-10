"""Kill switch: owns one global hotkey and runs the overlay app inside a Windows Job Object.

  .venv\\Scripts\\pythonw -m copilot.supervisor [copilot.main flags]   # usually via scripts\\start.ps1

Ctrl+Alt+Shift+K kills the app if it runs (TerminateJobObject: every process in
the job, ~2 ms) and starts it again with the same flags if it doesn't. Ctrl+Alt+
Shift+Q kills the app and exits the supervisor. The app's own Ctrl+Alt+Q quits only
the app; the next Ctrl+Alt+Shift+K starts it again. The close button on the cards panel
quits the app with CLOSE_EXIT_CODE, and the supervisor sees it and exits too (as Ctrl+Alt+
Shift+Q does), so the mouse kill / restart can't bring the app back.

It also hosts the mouse map (copilot/ui/mouse_map.py): Back + Forward together is
the same kill / restart toggle, and the other mouse controls are sent to the app
as its own hotkeys, only while the app holds them (not while it starts or quits,
else they would land in the focused window). --no-mouse leaves the mouse alone.

If the app dies of a native crash (exit status 0xC0000000 and up) after running at
least RESTART_MIN_S, it is started again; a normal or Python-error exit is left alone.
Supervisor rows in the session's events.jsonl carry src="supervisor".

The job matters because the venv pythonw.exe is a launcher with the real app as
its child, and the app starts claude.exe workers: killing one pid would orphan the
rest. The app is put in the job while suspended, so every descendant lands in it,
and the job kills everything if the supervisor itself dies.
"""

from .logfile import log_to_file_without_console

if __name__ == "__main__":
    log_to_file_without_console("supervisor")  # first, so an import failure below reaches the log under pythonw

import ctypes  # noqa: E402
import os  # noqa: E402
import queue  # noqa: E402
import subprocess  # noqa: E402
import sys  # noqa: E402
import time  # noqa: E402
from ctypes import wintypes  # noqa: E402
from pathlib import Path  # noqa: E402

from .exit_codes import CLOSE_EXIT_CODE  # noqa: E402
from .session_log import SessionLog  # noqa: E402
from .ui.hotkeys import HotkeyThread, send, taken  # noqa: E402
from .ui.mouse_map import ACTIONS, MouseHookThread  # noqa: E402

ROOT = Path(__file__).resolve().parent.parent
HOTKEYS = {"toggle": "ctrl+alt+shift+k", "exit": "ctrl+alt+shift+q"}
DEBOUNCE_S = 1.0  # a double press must not kill and restart
POLL_S = 1.0  # how often a quiet supervisor checks whether the app ended by itself
RESTART_MIN_S = 10.0  # a crash sooner than this after start is not retried (no restart loop)
MAX_AUTO_RESTARTS = 3    # at most this many auto-restarts...
RESTART_WINDOW_S = 300.0  # ...within any 5-minute window; past it the app stays dead until a manual toggle

_kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
_ntdll = ctypes.WinDLL("ntdll")
_kernel32.CreateJobObjectW.restype = wintypes.HANDLE
_kernel32.CreateJobObjectW.argtypes = [ctypes.c_void_p, wintypes.LPCWSTR]
_kernel32.SetInformationJobObject.argtypes = [wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD]
_kernel32.AssignProcessToJobObject.argtypes = [wintypes.HANDLE, wintypes.HANDLE]
_kernel32.TerminateJobObject.argtypes = [wintypes.HANDLE, wintypes.UINT]
_kernel32.QueryInformationJobObject.argtypes = [wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD,
                                                ctypes.c_void_p]
_kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
_ntdll.NtResumeProcess.argtypes = [wintypes.HANDLE]
_ntdll.NtResumeProcess.restype = ctypes.c_long

_JOB_BASIC_ACCOUNTING = 1
_JOB_EXTENDED_LIMITS = 9
_KILL_ON_JOB_CLOSE = 0x2000
_CREATE_SUSPENDED = 0x4


class _BasicLimit(ctypes.Structure):
    _fields_ = [("PerProcessUserTimeLimit", ctypes.c_longlong), ("PerJobUserTimeLimit", ctypes.c_longlong),
                ("LimitFlags", wintypes.DWORD), ("MinimumWorkingSetSize", ctypes.c_size_t),
                ("MaximumWorkingSetSize", ctypes.c_size_t), ("ActiveProcessLimit", wintypes.DWORD),
                ("Affinity", ctypes.c_size_t), ("PriorityClass", wintypes.DWORD), ("SchedulingClass", wintypes.DWORD)]


class _ExtendedLimit(ctypes.Structure):
    _fields_ = [("Basic", _BasicLimit), ("Io", ctypes.c_ulonglong * 6), ("ProcessMemoryLimit", ctypes.c_size_t),
                ("JobMemoryLimit", ctypes.c_size_t), ("PeakProcessMemoryUsed", ctypes.c_size_t),
                ("PeakJobMemoryUsed", ctypes.c_size_t)]


class _Accounting(ctypes.Structure):
    _fields_ = [("TotalUserTime", ctypes.c_longlong), ("TotalKernelTime", ctypes.c_longlong),
                ("ThisPeriodTotalUserTime", ctypes.c_longlong), ("ThisPeriodTotalKernelTime", ctypes.c_longlong),
                ("TotalPageFaultCount", wintypes.DWORD), ("TotalProcesses", wintypes.DWORD),
                ("ActiveProcesses", wintypes.DWORD), ("TotalTerminatedProcesses", wintypes.DWORD)]


class AppJob:
    """The overlay app and all its descendants in one Job Object."""

    def __init__(self, args: list[str]) -> None:
        self.args = args
        self._job = None
        self._proc: subprocess.Popen | None = None
        self.session: SessionLog | None = None  # the running app's session record
        self._started = 0.0
        self._auto_restarts: list[float] = []  # recent auto-restart times, for the restart bound
        self._closed = False  # the close button quit the app: a toggle must not resurrect it

    @property
    def closed(self) -> bool:
        return self._closed

    def event(self, kind: str, **fields) -> None:
        """A supervisor row in the app's events.jsonl; a full disk must not take the supervisor down."""
        if self.session:
            try:
                self.session.event(kind, src="supervisor", **fields)
            except OSError as exc:
                print(f"supervisor: session log write failed: {exc}")

    def running(self) -> bool:
        if not self._job:
            return False
        acct = _Accounting()
        _kernel32.QueryInformationJobObject(self._job, _JOB_BASIC_ACCOUNTING, ctypes.byref(acct),
                                            ctypes.sizeof(acct), None)
        return acct.ActiveProcesses > 0

    def start(self, cause: str = "launch") -> None:
        self._close()
        self._closed = False
        job = _kernel32.CreateJobObjectW(None, None)
        if not job:
            raise RuntimeError(f"CreateJobObjectW failed ({ctypes.get_last_error()})")
        try:
            self.session = SessionLog()
            # COPILOT_SESSION_T0: the app's SessionLog can take it as its `t` base, so both writers share one clock
            proc = subprocess.Popen([_pythonw(), "-m", "copilot.main", *self.args], cwd=ROOT,
                                    creationflags=_CREATE_SUSPENDED,
                                    env={**os.environ, "COPILOT_SESSION": self.session.id,
                                         "COPILOT_SESSION_T0": repr(self.session._t0)})
        except BaseException:
            _kernel32.CloseHandle(job)
            raise
        limits = _ExtendedLimit()
        limits.Basic.LimitFlags = _KILL_ON_JOB_CLOSE  # supervisor gone -> app gone
        if not _kernel32.SetInformationJobObject(job, _JOB_EXTENDED_LIMITS, ctypes.byref(limits),
                                                 ctypes.sizeof(limits)):
            # a job without _KILL_ON_JOB_CLOSE voids the kill-switch contract: the app and its
            # claude.exe workers would outlive the supervisor
            proc.kill()
            _kernel32.CloseHandle(job)
            raise RuntimeError(f"SetInformationJobObject failed ({ctypes.get_last_error()})")
        self._started = time.monotonic()
        self.event("app_start", pid=proc.pid, args=self.args, cause=cause)
        if not _kernel32.AssignProcessToJobObject(job, int(proc._handle)):
            print(f"supervisor: AssignProcessToJobObject failed ({ctypes.get_last_error()}); killing the app")
            proc.kill()
            _kernel32.CloseHandle(job)
            return
        status = _ntdll.NtResumeProcess(int(proc._handle))
        if status:
            print(f"supervisor: NtResumeProcess failed (0x{status & 0xFFFFFFFF:08X}); killing the app")
            _kernel32.TerminateJobObject(job, 1)
            _kernel32.CloseHandle(job)
            return
        self._job = job
        self._proc = proc
        print(f"{time.strftime('%H:%M:%S')} started app (pid {proc.pid})")

    def kill(self, cause: str) -> None:
        if self._job:
            _kernel32.TerminateJobObject(self._job, 1)
            print(f"{time.strftime('%H:%M:%S')} killed app ({cause})")
            self.event("app_kill", cause=cause, ran_for_s=round(time.monotonic() - self._started, 1))
        self._close()

    def exit_code(self) -> int | None:
        """The app's exit code once it ended by itself; None while it runs or after kill()."""
        return self._proc.poll() if self._job and self._proc else None

    def _auto_restart_due(self) -> bool:
        """At most MAX_AUTO_RESTARTS auto-restarts in any RESTART_WINDOW_S window; past that a
        crash-looping app stays dead (a manual Ctrl+Alt+Shift+K still starts it)."""
        now = time.monotonic()
        self._auto_restarts = [t for t in self._auto_restarts if now - t < RESTART_WINDOW_S]
        if len(self._auto_restarts) >= MAX_AUTO_RESTARTS:
            return False
        self._auto_restarts.append(now)
        return True

    def ended(self, code: int) -> None:
        """The app ended by itself: close the job (and any leftover workers); restart it after a native crash."""
        ran = time.monotonic() - self._started
        crashed = code >= 0xC0000000
        restart = crashed and ran >= RESTART_MIN_S
        closed = code == CLOSE_EXIT_CODE  # the close button: the supervisor ends too (see main)
        if restart and not self._auto_restart_due():
            restart = False
            print(f"{time.strftime('%H:%M:%S')} auto-restart limit ({MAX_AUTO_RESTARTS} in "
                  f"{RESTART_WINDOW_S / 60:.0f} min): staying dead until Ctrl+Alt+Shift+K")
            self.event("auto_restart_limited", restarts=len(self._auto_restarts))
        print(f"{time.strftime('%H:%M:%S')} app exited (code 0x{code & 0xFFFFFFFF:X}, ran {ran:.0f}s)"
              + ("; restarting" if restart else "") + ("; close button" if closed else ""))
        fields = {"cause": "close button"} if closed else {}
        self.event("app_exit", code=code, crashed=crashed, ran_for_s=round(ran, 1), restart=restart, **fields)
        self._closed = closed
        self._close()
        if restart:
            self.start("auto-restart after crash")

    def poll(self) -> bool:
        """Check whether the app ended by itself. True when the supervisor should exit too (close button)."""
        code = self.exit_code()
        if code is None:
            return False
        self.ended(code)
        return code == CLOSE_EXIT_CODE

    def _close(self) -> None:
        if self._job:
            _kernel32.CloseHandle(self._job)
            self._job = None
        self._proc = None


def _pythonw() -> str:
    """pythonw beside this interpreter, so the app gets no console (and no taskbar button)."""
    exe = Path(sys.executable)
    pythonw = exe.with_name("pythonw.exe")
    return str(pythonw if pythonw.exists() else exe)


def main() -> None:
    log_to_file_without_console("supervisor")
    events: queue.Queue[str] = queue.Queue()
    hotkeys = HotkeyThread(HOTKEYS, events.put)
    hotkeys.start()
    hotkeys.ready.wait(5)
    if hotkeys.failed:  # also the single-instance guard: a running supervisor owns these combos
        print("supervisor: hotkeys taken (already running?): " + ", ".join(hotkeys.failed))
        hotkeys.stop()
        sys.exit(1)

    args = sys.argv[1:]
    mouse = None
    if "--no-mouse" in args:
        args.remove("--no-mouse")
    else:
        mouse = MouseHookThread(lambda name: events.put("mouse:" + name))
        mouse.start()
        mouse.ready.wait(5)
        if mouse.failed:
            print(f"supervisor: mouse map off: {mouse.failed}")

    app = AppJob(args)
    try:
        app.start()
    except Exception as exc:  # keep the hotkeys: Ctrl+Alt+Shift+K can try again
        print(f"{time.strftime('%H:%M:%S')} supervisor: start failed: {type(exc).__name__}: {exc}")
    last = time.monotonic()
    while True:
        try:
            action = events.get(timeout=POLL_S)
        except queue.Empty:
            action = ""
        now = time.monotonic()
        closed = False
        if not action:
            try:  # a failing poll must not take the supervisor and its hotkeys down
                closed = app.poll()
            except Exception as exc:
                print(f"{time.strftime('%H:%M:%S')} supervisor: poll failed: {type(exc).__name__}: {exc}")
        if action == "exit" or closed:
            if action == "exit":
                app.kill("supervisor exit (Ctrl+Alt+Shift+Q)")
            hotkeys.stop()
            if mouse:
                mouse.stop()
            print(f"{time.strftime('%H:%M:%S')} supervisor exit" + (" (close button)" if closed else ""))
            return
        try:  # nothing below may take the supervisor and its hotkeys down
            if not action:
                continue
            if action.startswith("mouse:") and action != "mouse:toggle":
                # a smooth-scroll flick enqueues dozens of the same action: collapse runs of one
                # action into a single send (distinct actions keep their order)
                names = [action.removeprefix("mouse:")]
                held = []  # drained non-mouse actions are queued back, not dropped
                while True:
                    try:
                        nxt = events.get_nowait()
                    except queue.Empty:
                        break
                    if nxt.startswith("mouse:") and nxt != "mouse:toggle":
                        name = nxt.removeprefix("mouse:")
                        if name != names[-1]:
                            names.append(name)
                    else:
                        held.append(nxt)
                for item in reversed(held):
                    events.put(item)
                for name in names:
                    # only while the app holds the combo: while it starts or quits the keys would land in
                    # whatever window has focus (Ctrl+Alt+S, Ctrl+Alt+L in an IDE)
                    sent = app.running() and taken(ACTIONS[name])
                    if sent:
                        send(ACTIONS[name])
                    app.event("mouse_action", action=name, sent=sent)
                continue
            source = "mouse Back+Forward" if action == "mouse:toggle" else "Ctrl+Alt+Shift+K"
            if now - last < DEBOUNCE_S:
                app.event("toggle_debounced", source=source, since_last_s=round(now - last, 2))
                continue
            last = now
            if app.running():
                app.kill(source)
            elif app.closed or app.exit_code() == CLOSE_EXIT_CODE:
                # the close button quit the app and a poll hasn't noticed yet: stay dead
                print(f"{time.strftime('%H:%M:%S')} toggle ignored (close button)")
                app.event("toggle_ignored", source=source, reason="close button")
            else:
                app.start(source)
        except Exception as exc:  # a failed restart must not take the supervisor and its hotkeys down
            print(f"{time.strftime('%H:%M:%S')} supervisor: {action or 'poll'} failed: {type(exc).__name__}: {exc}")


if __name__ == "__main__":
    main()
