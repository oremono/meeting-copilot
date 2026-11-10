"""Mouse side buttons as copilot controls, via a low-level mouse hook (WH_MOUSE_LL).

Back, Forward and wheel click lose their default functions while the hook runs;
left, right and plain scrolling are untouched. A hook can swallow events (raw
input can't), so Back never navigates a browser. The hook doesn't see which
device sent an event: on this machine only the ASUS mouse has these buttons.

  Back                    screenshot and answer   (fires on release)
  Forward                 dismiss the shown card  (fires on release)
  Wheel click             click-through on/off
  Hold Back + scroll      page the code pane
  Hold Forward + scroll   scroll the cards
  Hold Back + wheel click     move windows out of the way
  Hold Forward + wheel click  listening on/off
  Back + Forward together     kill / restart (the supervisor itself)

Back and Forward fire on release, and only if nothing else happened while held.
Back + Forward toggles only from a clean press: not when either button already took
part in a chord (held for scrolling, or the toggle just fired and one is still held).
A button-up can be lost (released on the secure desktop: Win+L, UAC), and the hook
swallows the side buttons, so GetAsyncKeyState can't tell. Pressing a button that is
still marked held proves its up was lost: that press starts it fresh. No timeout, since
holding Back to read code for a while and then scrolling is normal. Back + Forward also
needs both presses within TOGETHER_S, so a lost Back-up plus a later Forward tap is a
dismiss, not a kill.
Windows drops a hook whose callback is slow, so the callback only updates
`Chords` and queues an action name; the caller does the work.
"""

import ctypes
import threading
import time
from collections.abc import Callable
from ctypes import wintypes

BACK, FORWARD, MIDDLE = "back", "forward", "middle"

# action -> app hotkey spec (sent as synthetic keys) or "toggle" (the supervisor's kill switch)
ACTIONS = {
    "screenshot": "ctrl+alt+s",
    "dismiss": "ctrl+alt+x",
    "click_through": "ctrl+alt+t",
    "code_page_up": "ctrl+alt+k",   # not ctrl+alt+up: some Intel drivers rotate the screen on it
    "code_page_down": "ctrl+alt+j",
    "cards_up": "ctrl+alt+u",
    "cards_down": "ctrl+alt+n",
    "place": "ctrl+alt+p",
    "listen": "ctrl+alt+l",
    "toggle": "toggle",
}
TOGETHER_S = 1.0  # Back + Forward count as the kill chord only when pressed this close together


class Chords:
    """Turns button and wheel events into actions. Returns (swallow, action or None) per event."""

    def __init__(self) -> None:
        self.held: set[str] = set()
        self.used: set[str] = set()  # held buttons that already took part in a chord
        self._down_at: dict[str, float] = {}

    def down(self, button: str, now: float | None = None) -> tuple[bool, str | None]:
        if button in self.held:  # pressed again while marked held: its button-up never reached the hook
            self.held.discard(button)
            self.used.discard(button)
        if button == MIDDLE:
            if BACK in self.held:
                self.used.add(BACK)
                return True, "place"
            if FORWARD in self.held:
                self.used.add(FORWARD)
                return True, "listen"
            return True, "click_through"
        self.held.add(button)
        now = time.monotonic() if now is None else now
        self._down_at[button] = now
        if {BACK, FORWARD} <= self.held:
            other = FORWARD if button == BACK else BACK
            if now - self._down_at.get(other, float("-inf")) > TOGETHER_S and not self.used & {BACK, FORWARD}:
                return True, None  # not a chord: a lost button-up or a slow second press; both stay taps
            clean = not self.used & {BACK, FORWARD}  # neither is mid-chord, nor left over from a toggle
            self.used |= {BACK, FORWARD}
            return True, "toggle" if clean else None
        return True, None

    def up(self, button: str, now: float | None = None) -> tuple[bool, str | None]:
        if button == MIDDLE:
            return True, None
        was_held = button in self.held
        self.held.discard(button)
        if not was_held or button in self.used:
            self.used.discard(button)
            return True, None
        return True, "screenshot" if button == BACK else "dismiss"

    def wheel(self, delta: int, now: float | None = None) -> tuple[bool, str | None]:
        if BACK in self.held:
            self.used.add(BACK)
            return True, "code_page_up" if delta > 0 else "code_page_down"
        if FORWARD in self.held:
            self.used.add(FORWARD)
            return True, "cards_up" if delta > 0 else "cards_down"
        return False, None


_user32 = ctypes.WinDLL("user32", use_last_error=True)
_kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
_HOOKPROC = ctypes.WINFUNCTYPE(ctypes.c_ssize_t, ctypes.c_int, wintypes.WPARAM, wintypes.LPARAM)
_user32.SetWindowsHookExW.restype = wintypes.HHOOK
_user32.SetWindowsHookExW.argtypes = [ctypes.c_int, _HOOKPROC, wintypes.HINSTANCE, wintypes.DWORD]
_user32.CallNextHookEx.restype = ctypes.c_ssize_t
_user32.CallNextHookEx.argtypes = [wintypes.HHOOK, ctypes.c_int, wintypes.WPARAM, wintypes.LPARAM]
_user32.UnhookWindowsHookEx.argtypes = [wintypes.HHOOK]
_user32.GetMessageW.argtypes = [ctypes.POINTER(wintypes.MSG), wintypes.HWND, wintypes.UINT, wintypes.UINT]
_user32.PostThreadMessageW.argtypes = [wintypes.DWORD, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM]
_kernel32.GetModuleHandleW.restype = wintypes.HMODULE
_kernel32.GetModuleHandleW.argtypes = [wintypes.LPCWSTR]

_WH_MOUSE_LL = 14
_WM_QUIT = 0x0012
_WM_MBUTTONDOWN, _WM_MBUTTONUP = 0x0207, 0x0208
_WM_MOUSEWHEEL = 0x020A
_WM_XBUTTONDOWN, _WM_XBUTTONUP = 0x020B, 0x020C
_LLMHF_INJECTED = 0x1
_LLMHF_LOWER_IL_INJECTED = 0x2  # injected by a lower-integrity process (e.g. the supervisor's SendInput)
_INJECTED_MASK = _LLMHF_INJECTED | _LLMHF_LOWER_IL_INJECTED


class _MSLLHOOKSTRUCT(ctypes.Structure):
    _fields_ = [("pt", wintypes.POINT), ("mouseData", wintypes.DWORD), ("flags", wintypes.DWORD),
                ("time", wintypes.DWORD), ("dwExtraInfo", ctypes.c_size_t)]


class MouseHookThread(threading.Thread):
    """Calls on_action(name) from the hook thread; keep it to a queue put."""

    def __init__(self, on_action: Callable[[str], None]) -> None:
        super().__init__(name="mouse-hook", daemon=True)
        self._on_action = on_action
        self._chords = Chords()
        self._proc = _HOOKPROC(self._hook)  # keep a reference: the hook calls into it
        self._hook_handle = None
        self._thread_id = 0
        self.failed = ""
        self.ready = threading.Event()

    def _hook(self, code: int, wparam: int, lparam: int) -> int:
        try:
            return self._handle(code, wparam, lparam)
        except Exception as exc:  # ctypes swallows callback errors: make the hook death visible instead
            print(f"mouse hook callback error: {type(exc).__name__}: {exc}", flush=True)
            return _user32.CallNextHookEx(None, code, wparam, lparam)

    def _handle(self, code: int, wparam: int, lparam: int) -> int:
        if code == 0:
            ev = ctypes.cast(lparam, ctypes.POINTER(_MSLLHOOKSTRUCT)).contents
            if not ev.flags & _INJECTED_MASK:
                result = None
                if wparam in (_WM_XBUTTONDOWN, _WM_XBUTTONUP):
                    button = BACK if (ev.mouseData >> 16) == 1 else FORWARD
                    result = (self._chords.down if wparam == _WM_XBUTTONDOWN else self._chords.up)(button)
                elif wparam == _WM_MBUTTONDOWN:
                    result = self._chords.down(MIDDLE)
                elif wparam == _WM_MBUTTONUP:
                    result = self._chords.up(MIDDLE)
                elif wparam == _WM_MOUSEWHEEL:
                    result = self._chords.wheel(ctypes.c_short(ev.mouseData >> 16).value)
                if result:
                    swallow, action = result
                    if action:
                        self._on_action(action)
                    if swallow:
                        return 1
        return _user32.CallNextHookEx(None, code, wparam, lparam)

    def run(self) -> None:
        self._thread_id = _kernel32.GetCurrentThreadId()
        self._hook_handle = _user32.SetWindowsHookExW(_WH_MOUSE_LL, self._proc, _kernel32.GetModuleHandleW(None), 0)
        if not self._hook_handle:
            self.failed = f"SetWindowsHookExW failed ({ctypes.get_last_error()})"
        self.ready.set()
        if self.failed:
            return
        msg = wintypes.MSG()
        while _user32.GetMessageW(ctypes.byref(msg), None, 0, 0) > 0:
            pass
        _user32.UnhookWindowsHookEx(self._hook_handle)

    def stop(self) -> None:
        if self._thread_id:
            _user32.PostThreadMessageW(self._thread_id, _WM_QUIT, 0, 0)
