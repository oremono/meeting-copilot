from types import SimpleNamespace

from PIL import Image

from copilot import screenshot


class FakeShot:
    def __init__(self, mon):
        self.size = (mon["width"], mon["height"])
        self.rgb = bytes([mon["left"] % 256, 0, 0]) * (mon["width"] * mon["height"])


class FakeMSS:
    def __init__(self, monitors):
        self.monitors = monitors
        self.grabbed = []

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def grab(self, mon):
        self.grabbed.append(mon)
        return FakeShot(mon)


def _patch(monkeypatch, monitors, cursor=(0, 0)):
    sct = FakeMSS(monitors)
    monkeypatch.setattr(screenshot.mss, "MSS", lambda: sct)

    def get_cursor_pos(ref):
        ref.x, ref.y = cursor

    monkeypatch.setattr(screenshot, "wintypes", SimpleNamespace(POINT=lambda: SimpleNamespace(x=0, y=0)))
    monkeypatch.setattr(screenshot, "ctypes", SimpleNamespace(
        byref=lambda pt: pt, windll=SimpleNamespace(user32=SimpleNamespace(GetCursorPos=get_cursor_pos))))
    return sct


def _mon(left, top, width, height):
    return {"left": left, "top": top, "width": width, "height": height}


def test_monitor_image_is_none_without_monitors(monkeypatch):
    sct = _patch(monkeypatch, [])
    assert screenshot.grab_monitor_image() is None
    assert sct.grabbed == []


def test_monitor_image_is_none_with_only_the_aggregate_monitor(monkeypatch):
    sct = _patch(monkeypatch, [_mon(0, 0, 100, 50)])
    assert screenshot.grab_monitor_image() is None
    assert sct.grabbed == []


def test_monitor_image_grabs_the_monitor_under_the_cursor(monkeypatch):
    left, right = _mon(0, 0, 40, 30), _mon(40, 0, 20, 10)
    sct = _patch(monkeypatch, [_mon(0, 0, 60, 30), left, right], cursor=(45, 5))
    img = screenshot.grab_monitor_image()
    assert sct.grabbed == [right]
    assert img.size == (20, 10)


def test_monitor_image_falls_back_to_the_first_monitor_and_resizes(monkeypatch):
    big = _mon(0, 0, 3136, 100)
    sct = _patch(monkeypatch, [big, big], cursor=(-5, -5))
    img = screenshot.grab_monitor_image()
    assert sct.grabbed == [big]
    assert max(img.size) == screenshot.MAX_EDGE


def test_monitor_under_cursor_wraps_png_or_propagates_none(monkeypatch):
    monkeypatch.setattr(screenshot, "grab_monitor_image", lambda: None)
    assert screenshot.grab_monitor_under_cursor() is None
    monkeypatch.setattr(screenshot, "grab_monitor_image", lambda: Image.new("RGB", (4, 3)))
    png = screenshot.grab_monitor_under_cursor()
    assert png.startswith(b"\x89PNG")
