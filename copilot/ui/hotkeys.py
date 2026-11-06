"""Global hotkeys via RegisterHotKey on a dedicated thread with its own message loop.

RegisterHotKey sees only the registered combos (no keyboard hook), needs no
admin rights, and fails cleanly when another app owns a combo.
"""

import ctypes
import threading
import time
from collections.abc import Callable
from ctypes import wintypes

_user32 = ctypes.WinDLL("user32", use_last_error=True)
_kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
_user32.RegisterHotKey.argtypes = [wintypes.HWND, ctypes.c_int, wintypes.UINT, wintypes.UINT]
_user32.UnregisterHotKey.argtypes = [wintypes.HWND, ctypes.c_int]
_user32.GetMessageW.argtypes = [ctypes.POINTER(wintypes.MSG), wintypes.HWND, wintypes.UINT, wintypes.UINT]
_user32.PostThreadMessageW.argtypes = [wintypes.DWORD, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM]
_user32.GetAsyncKeyState.argtypes = [ctypes.c_int]
_user32.GetAsyncKeyState.restype = ctypes.c_short

_MODS = {"alt": 0x1, "ctrl": 0x2, "shift": 0x4, "win": 0x8}
_MOD_NOREPEAT = 0x4000
_WM_HOTKEY = 0x0312
_WM_QUIT = 0x0012
_KEYS = {
    "up": 0x26, "down": 0x28, "left": 0x25, "right": 0x27,
    "pageup": 0x21, "pagedown": 0x22, "home": 0x24, "end": 0x23, "space": 0x20,
    "=": 0xBB, "-": 0xBD, "[": 0xDB, "]": 0xDD, ",": 0xBC, ".": 0xBE, "/": 0xBF,
}


def parse(spec: str) -> tuple[int, int]:
    """'ctrl+alt+shift+c' -> (modifiers, virtual key)."""
    *mods, key = [p.strip().lower() for p in spec.split("+")]
    modifiers = 0
    for m in mods:
        modifiers |= _MODS[m]
    if key in _KEYS:
        vk = _KEYS[key]
    elif len(key) == 1 and key.isalnum():
        vk = ord(key.upper())
    elif key.startswith("f") and key[1:].isdigit():
        vk = 0x6F + int(key[1:])
    else:
        raise ValueError(f"unknown key in hotkey {spec!r}")
    return modifiers, vk


class _KeybdInput(ctypes.Structure):
    _fields_ = [("wVk", wintypes.WORD), ("wScan", wintypes.WORD), ("dwFlags", wintypes.DWORD),
                ("time", wintypes.DWORD), ("dwExtraInfo", ctypes.c_size_t)]


class _MouseInput(ctypes.Structure):  # only here so the union has the size SendInput expects
    _fields_ = [("dx", wintypes.LONG), ("dy", wintypes.LONG), ("mouseData", wintypes.DWORD),
                ("dwFlags", wintypes.DWORD), ("time", wintypes.DWORD), ("dwExtraInfo", ctypes.c_size_t)]


class _Input(ctypes.Structure):
    class _U(ctypes.Union):
        _fields_ = [("ki", _KeybdInput), ("mi", _MouseInput)]
    _fields_ = [("type", wintypes.DWORD), ("u", _U)]


_user32.SendInput.argtypes = [wintypes.UINT, ctypes.POINTER(_Input), ctypes.c_int]
_MOD_VKS = [(0x2, 0x11), (0x1, 0x12), (0x4, 0x10), (0x8, 0x5B)]  # ctrl, alt, shift, win
_KEYEVENTF_KEYUP = 0x2
_SHIFT_VKS = (0xA0, 0xA1)  # left, right shift
_PROBE_ID = 0xBFFF  # last application hotkey id; only held for the instant of a probe


def key_events(mods: int, vk: int, shifts_down: list[int]) -> list[tuple[int, int]]:
    """(vk, flags) to inject. A physically held Shift is lifted for the combo and pressed again after,
    so Ctrl+Alt+K can't become Ctrl+Alt+Shift+K (the supervisor's kill switch)."""
    keys = [v for bit, v in _MOD_VKS if mods & bit] + [vk]
    lift = [] if mods & _MODS["shift"] else shifts_down
    return ([(v, _KEYEVENTF_KEYUP) for v in lift] + [(v, 0) for v in keys]
            + [(v, _KEYEVENTF_KEYUP) for v in reversed(keys)] + [(v, 0) for v in lift])


def taken(spec: str) -> bool:
    """True if some thread or app holds this combo now (probe: register it, release at once)."""
    mods, vk = parse(spec)
    if _user32.RegisterHotKey(None, _PROBE_ID, mods | _MOD_NOREPEAT, vk):
        _user32.UnregisterHotKey(None, _PROBE_ID)
        return False
    return True


def send(spec: str) -> None:
    """Type a combo as synthetic input; RegisterHotKey fires for it like for a real key press."""
    mods, vk = parse(spec)
    events = key_events(mods, vk, [v for v in _SHIFT_VKS if _user32.GetAsyncKeyState(v) & 0x8000])
    inputs = (_Input * len(events))()
    for i, (v, flags) in enumerate(events):
        inputs[i].type = 1  # INPUT_KEYBOARD
        inputs[i].u.ki = _KeybdInput(v, 0, flags, 0, 0)
    _user32.SendInput(len(events), inputs, ctypes.sizeof(_Input))


class HotkeyThread(threading.Thread):
    """Calls on_fire(action) from this thread; the caller marshals to its own loop."""

    def __init__(self, bindings: dict[str, str | list[str]], on_fire: Callable[[str], None]) -> None:
        super().__init__(name="hotkeys", daemon=True)
        self._bindings = bindings  # action -> spec, or several specs (e.g. a fallback combo)
        self._on_fire = on_fire
        self._thread_id = 0
        self.failed: list[str] = []  # "action (spec)" combos another app already owns
        self.ready = threading.Event()

    def run(self) -> None:
        self._thread_id = _kernel32.GetCurrentThreadId()
        ids: dict[int, str] = {}
        pairs = [(action, spec) for action, specs in self._bindings.items()
                 for spec in ([specs] if isinstance(specs, str) else specs)]
        for i, (action, spec) in enumerate(pairs, start=1):
            mods, vk = parse(spec)
            # the supervisor's taken() probe holds a combo for microseconds: one retry covers that race
            if _user32.RegisterHotKey(None, i, mods | _MOD_NOREPEAT, vk) or                     (time.sleep(0.05) or _user32.RegisterHotKey(None, i, mods | _MOD_NOREPEAT, vk)):
                ids[i] = action
            else:
                self.failed.append(f"{action} ({spec})")
        self.ready.set()
        msg = wintypes.MSG()
        while _user32.GetMessageW(ctypes.byref(msg), None, 0, 0) > 0:
            if msg.message == _WM_HOTKEY and msg.wParam in ids:
                self._on_fire(ids[msg.wParam])
        for i in ids:
            _user32.UnregisterHotKey(None, i)

    def stop(self) -> None:
        if self._thread_id:
            _user32.PostThreadMessageW(self._thread_id, _WM_QUIT, 0, 0)
