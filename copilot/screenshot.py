"""Grab the monitor under the mouse cursor for inline image blocks."""

import ctypes
import io
from ctypes import wintypes

import mss
from PIL import Image

# Claude downsizes anything with a long edge over ~1568 px, so do it here and send less.
MAX_EDGE = 1568


def grab_monitor_image() -> Image.Image | None:
    """None when MSS reports no monitors (eg a locked or disconnected session)."""
    pt = wintypes.POINT()
    ctypes.windll.user32.GetCursorPos(ctypes.byref(pt))
    with mss.MSS() as sct:
        monitors = sct.monitors[1:]
        if not monitors:
            return None
        mon = next((m for m in monitors
                    if m["left"] <= pt.x < m["left"] + m["width"] and m["top"] <= pt.y < m["top"] + m["height"]),
                   monitors[0])
        shot = sct.grab(mon)
    img = Image.frombytes("RGB", shot.size, shot.rgb)
    if max(img.size) > MAX_EDGE:
        img.thumbnail((MAX_EDGE, MAX_EDGE), Image.LANCZOS)
    return img


def png_bytes(img: Image.Image) -> bytes:
    buf = io.BytesIO()
    img.save(buf, format="PNG", optimize=True)
    return buf.getvalue()


def grab_monitor_under_cursor() -> bytes | None:
    img = grab_monitor_image()
    return png_bytes(img) if img is not None else None
