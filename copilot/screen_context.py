"""What's on screen, kept fresh in the background: foreground app, title, OCR text, image.

The gate needs screen text (Jev is text-only); answers about on-screen code get
the image. Refreshing every few seconds keeps OCR off the question's critical
path. The overlay windows are excluded from capture (`WDA_EXCLUDEFROMCAPTURE`,
`copilot/ui/panel.py`), so these grabs never contain them.

Browser windows lose their tab strip and toolbar before OCR, so other tab
titles never reach the gate. OCR lines are re-ordered column by column, so a
split layout (problem left, editor right) reads as two blocks, not interleaved.
"""

import asyncio
import ctypes
import hashlib
import os
import re
import time
from ctypes import wintypes
from dataclasses import dataclass, field

import mss
from PIL import Image

from .session_log import log_event

_user32 = ctypes.WinDLL("user32", use_last_error=True)
_kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
_PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
MAX_TEXT = 4000
FAILURES_TO_REPORT = 5  # consecutive failed refreshes before the streak is logged (once)
BROWSERS = {"chrome.exe", "msedge.exe", "firefox.exe", "brave.exe", "opera.exe", "vivaldi.exe", "arc.exe"}
# tab strip + toolbar of a maximised Chrome window at 100% scaling, measured on a 125% capture (114 px)
BROWSER_CHROME_DIP = 92
_GUTTER = re.compile(r"^\d{1,4}$")


@dataclass
class Foreground:
    app: str = ""
    title: str = ""
    rect: tuple[int, int, int, int] = (0, 0, 0, 0)  # left, top, right, bottom in physical pixels
    pid: int = 0
    dpi: int = 96


@dataclass
class ScreenSnapshot:
    app: str = ""
    title: str = ""
    text: str = ""
    image: Image.Image | None = field(default=None, repr=False)
    at: float = 0.0

    def packet(self) -> dict:
        return {"app": self.app, "title": self.title, "text": self.text}


def foreground() -> Foreground:
    hwnd = _user32.GetForegroundWindow()
    if not hwnd:
        return Foreground()
    length = _user32.GetWindowTextLengthW(hwnd)
    buf = ctypes.create_unicode_buffer(length + 1)
    _user32.GetWindowTextW(hwnd, buf, length + 1)
    rect = wintypes.RECT()
    _user32.GetWindowRect(hwnd, ctypes.byref(rect))
    pid = wintypes.DWORD()
    _user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
    app = ""
    handle = _kernel32.OpenProcess(_PROCESS_QUERY_LIMITED_INFORMATION, False, pid.value)
    if handle:
        size = wintypes.DWORD(1024)
        path = ctypes.create_unicode_buffer(1024)
        if _kernel32.QueryFullProcessImageNameW(handle, 0, path, ctypes.byref(size)):
            app = os.path.basename(path.value)
        _kernel32.CloseHandle(handle)
    dpi = _user32.GetDpiForWindow(hwnd) or 96
    return Foreground(app, buf.value, (rect.left, rect.top, rect.right, rect.bottom), pid.value, dpi)


def crop_browser_chrome(img: Image.Image, app: str, dpi: int) -> Image.Image:
    """Drop a browser's tab strip and toolbar (other tabs' titles, extensions)."""
    if app.lower() not in BROWSERS:
        return img
    top = round(BROWSER_CHROME_DIP * dpi / 96)
    return img.crop((0, top, img.width, img.height)) if img.height > top * 3 else img


@dataclass(frozen=True)
class OcrLine:
    x: float
    y: float
    w: float
    h: float
    text: str


def order_lines(lines: list[OcrLine], width: int) -> str:
    """Column-aware reading order; editor line-number gutters are dropped.

    Columns are the x-ranges covered by lines narrower than 60% of the image,
    split at vertical gaps of at least 1.5% of the width (min 20 px). Each line
    goes to the column holding its centre (wide lines: their left edge); within
    a column, top to bottom.
    """
    if not lines:
        return ""
    gap = max(20.0, 0.015 * width)
    spans = sorted((ln.x, ln.x + ln.w) for ln in lines if ln.w < 0.6 * width) or [(0.0, float(width))]
    columns: list[list[float]] = []
    for a, b in spans:
        if columns and a <= columns[-1][1] + gap:
            columns[-1][1] = max(columns[-1][1], b)
        else:
            columns.append([a, b])

    def distance(k: int, x: float) -> float:
        a, b = columns[k]
        return 0.0 if a <= x <= b else min(abs(x - a), abs(x - b))

    groups: list[list[OcrLine]] = [[] for _ in columns]
    for ln in lines:
        x = ln.x if ln.w >= 0.6 * width else ln.x + ln.w / 2
        groups[min(range(len(columns)), key=lambda k: distance(k, x))].append(ln)
    blocks = []
    for group in groups:
        if len(group) >= 3 and sum(bool(_GUTTER.match(ln.text.strip())) for ln in group) >= 0.7 * len(group):
            continue  # a column of line numbers
        blocks.append("\n".join(_rows(_drop_gutter(group, width))))
    return "\n\n".join(b for b in blocks if b)


def _drop_gutter(group: list[OcrLine], width: int) -> list[OcrLine]:
    """Remove an editor's line numbers: 3+ bare numbers stacked at one x, left of the other text."""
    digits = [ln for ln in group if _GUTTER.match(ln.text.strip())]
    rest = [ln for ln in group if not _GUTTER.match(ln.text.strip())]
    if len(digits) < 3 or not rest:
        return group
    xs = [ln.x for ln in digits]
    if max(xs) - min(xs) < 0.02 * width and max(ln.x + ln.w for ln in digits) <= min(ln.x for ln in rest) + 4:
        return rest
    return group


def _rows(group: list[OcrLine]) -> list[str]:
    """OCR often splits one visual line (syntax colours, wide gaps): rejoin pieces sharing a row, left to right."""
    rows: list[list[OcrLine]] = []
    for ln in sorted(group, key=lambda ln: ln.y + ln.h / 2):
        centre = ln.y + ln.h / 2
        if rows:
            last = rows[-1]
            last_centre = sum(r.y + r.h / 2 for r in last) / len(last)
            if abs(centre - last_centre) <= 0.5 * max(ln.h, max(r.h for r in last)):
                last.append(ln)
                continue
        rows.append([ln])
    return [" ".join(r.text for r in sorted(row, key=lambda r: r.x)) for row in rows]


def grab_region(rect: tuple[int, int, int, int]) -> Image.Image | None:
    left, top, right, bottom = rect
    if right - left < 50 or bottom - top < 50:
        return None
    with mss.MSS() as sct:
        shot = sct.grab({"left": left, "top": top, "width": right - left, "height": bottom - top})
    return Image.frombytes("RGB", shot.size, shot.rgb)


async def ocr(img: Image.Image) -> str:
    """Windows' built-in OCR (Windows.Media.Ocr), in column-aware reading order."""
    return order_lines(await ocr_lines(img), img.width)


async def ocr_lines(img: Image.Image) -> list[OcrLine]:
    """OCR lines with bounding boxes in the original image's pixels."""
    from winrt.windows.graphics.imaging import BitmapAlphaMode, BitmapPixelFormat, SoftwareBitmap
    from winrt.windows.media.ocr import OcrEngine
    from winrt.windows.storage.streams import DataWriter

    engine = OcrEngine.try_create_from_user_profile_languages()
    if engine is None:
        return []
    limit = OcrEngine.max_image_dimension
    scale = 1.0
    if max(img.size) > limit:
        scale = max(img.size) / limit
        img = img.copy()
        img.thumbnail((limit, limit))
    rgba = img.convert("RGBA")
    r, g, b, a = rgba.split()
    bgra = Image.merge("RGBA", (b, g, r, a)).tobytes()
    writer = DataWriter()
    writer.write_bytes(bgra)
    bitmap = SoftwareBitmap.create_copy_from_buffer(
        writer.detach_buffer(), BitmapPixelFormat.BGRA8, rgba.width, rgba.height, BitmapAlphaMode.PREMULTIPLIED)
    result = await engine.recognize_async(bitmap)
    lines = []
    for line in result.lines:
        rects = [w.bounding_rect for w in line.words]
        if not rects:
            continue
        x0, y0 = min(r.x for r in rects), min(r.y for r in rects)
        x1, y1 = max(r.x + r.width for r in rects), max(r.y + r.height for r in rects)
        lines.append(OcrLine(x0 * scale, y0 * scale, (x1 - x0) * scale, (y1 - y0) * scale, line.text))
    return lines


class ScreenWatcher:
    def __init__(self, interval: float = 2.5, ignore_pid: int | None = None) -> None:
        self.interval = interval
        self.snapshot = ScreenSnapshot()
        self._ignore_pid = ignore_pid if ignore_pid is not None else os.getpid()
        self._task: asyncio.Task | None = None
        self._last_hash = b""
        self.last_ocr_seconds = 0.0

    def start(self) -> None:
        if not self._task or self._task.done():
            self._task = asyncio.create_task(self._loop())

    async def stop(self) -> None:
        if self._task:
            self._task.cancel()
            await asyncio.gather(self._task, return_exceptions=True)
            self._task = None

    async def refresh(self) -> ScreenSnapshot:
        fg = foreground()
        if fg.pid == self._ignore_pid or not fg.app:
            return self.snapshot  # our overlay never takes focus, but be safe
        img = await asyncio.to_thread(grab_region, fg.rect)
        if img is not None:
            img = crop_browser_chrome(img, fg.app, fg.dpi)
        if img is None:
            self.snapshot = ScreenSnapshot(fg.app, fg.title, "", None, time.monotonic())
            self._last_hash = b""  # the text was blanked: the same frame coming back must be read again
            return self.snapshot
        digest = hashlib.blake2b(img.resize((64, 36)).tobytes(), digest_size=8).digest()
        text = self.snapshot.text
        if digest != self._last_hash or fg.title != self.snapshot.title:
            t0 = time.perf_counter()
            text = (await ocr(img))[:MAX_TEXT]
            self.last_ocr_seconds = time.perf_counter() - t0
            self._last_hash = digest
        self.snapshot = ScreenSnapshot(fg.app, fg.title, text, img, time.monotonic())
        return self.snapshot

    async def fresh_image(self) -> tuple[str, Image.Image | None]:
        """The foreground app and its window as it is now, without OCR (for a card that needs the screen right now).

        The app comes with the image so the caller can tell whether focus moved since the snapshot.
        """
        try:
            fg = foreground()
            if fg.pid == self._ignore_pid or not fg.app:
                return "", None
            img = await asyncio.to_thread(grab_region, fg.rect)
            return fg.app, crop_browser_chrome(img, fg.app, fg.dpi) if img is not None else None
        except Exception:
            return "", None

    async def _loop(self) -> None:
        failures = 0
        while True:
            try:
                await self.refresh()
                failures = 0
            except Exception as exc:
                failures += 1  # a failed grab or OCR keeps the previous snapshot
                if failures == FAILURES_TO_REPORT:
                    log_event("screen_loop_error", failures=failures, error=f"{type(exc).__name__}: {exc}"[:300])
            await asyncio.sleep(self.interval)
