"""Base window for the overlay: frameless, translucent, always on top, never takes focus,
left out of screen capture."""

import ctypes
from collections.abc import Callable
from ctypes import wintypes

from PySide6.QtCore import QPoint, Qt
from PySide6.QtGui import QGuiApplication, QMouseEvent, QShowEvent
from PySide6.QtWidgets import QFrame, QVBoxLayout, QWidget

_user32 = ctypes.WinDLL("user32", use_last_error=True)
_user32.SetWindowDisplayAffinity.argtypes = [wintypes.HWND, wintypes.DWORD]
_user32.GetWindowDisplayAffinity.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.DWORD)]
_WDA_EXCLUDEFROMCAPTURE = 0x11  # Windows 10 2004+: on screen, absent from BitBlt, DXGI and WGC captures

BG = "rgba(18, 20, 26, 246)"  # lower alpha lets text behind bleed through the code pane
FG = "#e6e8ee"
MUTED = "#8b93a7"
ACCENT = "#5aa9ff"
OK = "#5fd38d"
WARN = "#f2b84b"
ERR = "#ff6b6b"

BASE_STYLE = f"""
QFrame#panel {{ background: {BG}; border: 1px solid rgba(255,255,255,30); border-radius: 10px; }}
QLabel {{ color: {FG}; font-family: 'Segoe UI'; font-size: 10.5pt; }}
QLabel#status {{ color: {MUTED}; font-size: 9pt; }}
QPushButton#close {{ color: {MUTED}; background: transparent; border: none; border-radius: 3px;
                     font-family: 'Segoe UI'; font-size: 11pt; padding: 0 0 2px 0; }}
QPushButton#close:hover {{ color: {FG}; background: rgba(255,107,107,90); }}
QScrollArea, QScrollArea > QWidget > QWidget {{ background: transparent; border: none; }}
QScrollBar:vertical {{ width: 6px; background: transparent; }}
QScrollBar::handle:vertical {{ background: rgba(255,255,255,60); border-radius: 3px; min-height: 24px; }}
QScrollBar::add-line, QScrollBar::sub-line {{ height: 0; }}
"""


class Panel(QWidget):
    def __init__(self) -> None:
        super().__init__(None, Qt.FramelessWindowHint | Qt.WindowStaysOnTopHint | Qt.Tool
                         | Qt.WindowDoesNotAcceptFocus)
        self.setAttribute(Qt.WA_TranslucentBackground)
        self.setAttribute(Qt.WA_ShowWithoutActivating)
        self.setStyleSheet(BASE_STYLE)
        outer = QVBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)
        self.frame = QFrame(self)
        self.frame.setObjectName("panel")
        outer.addWidget(self.frame)
        self.body = QVBoxLayout(self.frame)
        self.body.setContentsMargins(12, 10, 12, 10)
        self.body.setSpacing(8)
        self.click_through = False
        self._drag_from: QPoint | None = None
        self.slot: tuple[int, int, int, int] | None = None  # area this panel may use: x, y, w, h
        self.min_width = 260
        self.min_height = 48
        self.on_capture_failed: Callable[[str], None] | None = None  # the app's notice, see setVisible

    # sizing: fill the slot's width, take only the height the content needs

    def set_slot(self, rect: tuple[int, int, int, int]) -> None:
        self.slot = rect
        self.fit()

    def content_height(self, width: int) -> int:
        """Height the content needs at this width; subclasses override."""
        return 10 ** 6

    def fit(self) -> None:
        if not self.slot:
            return
        x, y, w, h = self.slot
        if self._drag_from is not None:
            x, y = self.x(), self.y()  # mid-drag: resize in place, the release saves the position
        w = max(self.min_width, w)
        height = max(self.min_height, min(h, self.content_height(w)))
        if (self.x(), self.y(), self.width(), self.height()) != (x, y, w, height):
            self.setGeometry(x, y, w, height)

    def chrome_height(self) -> int:
        """Frame border plus body margins."""
        m = self.body.contentsMargins()
        return m.top() + m.bottom() + 2

    def set_click_through(self, on: bool) -> None:
        """Qt maps WindowTransparentForInput to WS_EX_TRANSPARENT; changing flags recreates the window."""
        self.click_through = on
        visible = self.isVisible()
        self.setWindowFlag(Qt.WindowTransparentForInput, on)
        if visible:
            self.show()  # setVisible applies the capture exclusion to the new native window before it shows

    # capture exclusion: a recreated native window (new flags) loses its affinity, so it is applied
    # before every show (the native window is created hidden first); a window that can't be excluded
    # stays hidden (fail closed) and on_capture_failed(message) is called so the app can say so

    def setVisible(self, visible: bool) -> None:
        if visible and not self.isVisible() and not self.exclude_from_capture():
            self._capture_failed()
            return
        super().setVisible(visible)

    def showEvent(self, e: QShowEvent) -> None:
        super().showEvent(e)
        if not self.exclude_from_capture():
            self._capture_failed()
            self.hide()

    def _capture_failed(self) -> None:
        message = (f"{type(self).__name__} hidden: can't exclude it from screen capture "
                   f"(error {ctypes.get_last_error()})")
        print(f"overlay: {message}")
        if self.on_capture_failed:
            self.on_capture_failed(message)

    def exclude_from_capture(self) -> bool:
        if QGuiApplication.platformName() != "windows":
            return True  # offscreen/minimal (tests): no real native window to capture
        hwnd = int(self.winId())  # creates the native window, still hidden, when it doesn't exist yet
        if self.capture_excluded():
            return True
        if not _user32.SetWindowDisplayAffinity(hwnd, _WDA_EXCLUDEFROMCAPTURE):
            print(f"overlay: SetWindowDisplayAffinity failed (error {ctypes.get_last_error()}); "
                  "this window shows in screen shares")
            return False
        return True

    def capture_excluded(self) -> bool:
        affinity = wintypes.DWORD()
        ok = _user32.GetWindowDisplayAffinity(int(self.winId()), ctypes.byref(affinity))
        return bool(ok) and affinity.value == _WDA_EXCLUDEFROMCAPTURE

    # drag to move while click-through is off

    def mousePressEvent(self, e: QMouseEvent) -> None:
        if e.button() == Qt.LeftButton:
            self._drag_from = e.globalPosition().toPoint() - self.frameGeometry().topLeft()

    def mouseMoveEvent(self, e: QMouseEvent) -> None:
        if self._drag_from is not None and e.buttons() & Qt.LeftButton:
            self.move(e.globalPosition().toPoint() - self._drag_from)

    def mouseReleaseEvent(self, e: QMouseEvent) -> None:
        if self._drag_from is not None and self.slot:
            _x, _y, w, h = self.slot
            self.slot = (self.x(), self.y(), w, h)  # the drag sticks: the next fit() keeps this position
        self._drag_from = None
