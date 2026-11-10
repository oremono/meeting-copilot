import asyncio

import pytest
from PIL import Image

import copilot.screen_context as screen_mod
from copilot.screen_context import OcrLine, ScreenSnapshot, ScreenWatcher, crop_browser_chrome, order_lines

W = 2000


def line(x, y, text, w=None):
    return OcrLine(x, y, w if w is not None else 9 * len(text), 20, text)


def test_split_layout_reads_as_two_blocks_and_drops_gutter():
    lines = [
        line(40, 100, "Shuffle the Array"),
        line(1100, 100, "Code"),
        line(40, 140, "Given the array nums consisting of 2n elements"),
        line(1060, 140, "1"), line(1100, 140, "var shuffle = function(nums, n) {"),
        line(40, 180, "Example 1:"),
        line(1060, 180, "2"), line(1100, 180, "  const out = [];"),
        line(1060, 220, "3"), line(1100, 220, "  return out;"),
        line(1060, 260, "4"), line(1100, 260, "};"),
    ]
    text = order_lines(lines, W)
    problem, code = text.split("\n\n")
    assert problem == "Shuffle the Array\nGiven the array nums consisting of 2n elements\nExample 1:"
    assert code == "Code\nvar shuffle = function(nums, n) {\n  const out = [];\n  return out;\n};"


def test_gutter_close_to_code_and_split_rows_are_fixed():
    lines = [
        line(1080, 140, "1"), line(1140, 139, "shuffle = function(nums, n) {"), line(1100, 141, "var"),
        line(1080, 180, "2"), line(1100, 180, "  return out;"),
        line(1080, 220, "3"), line(1100, 221, "};"),
    ]
    assert order_lines(lines, W) == "var shuffle = function(nums, n) {\n  return out;\n};"


def test_single_column_and_wide_lines_keep_order():
    lines = [line(40, 300, "third"), line(40, 100, "first"),
             line(30, 200, "a header that spans most of the window " * 3, w=1500)]
    assert order_lines(lines, W) == "first\n" + "a header that spans most of the window " * 3 + "\nthird"
    assert order_lines([], W) == ""


def test_browser_chrome_is_cropped_by_dpi():
    img = Image.new("RGB", (1000, 800))
    assert crop_browser_chrome(img, "chrome.exe", 120).size == (1000, 800 - 115)
    assert crop_browser_chrome(img, "Chrome.EXE", 96).size == (1000, 800 - 92)
    assert crop_browser_chrome(img, "Code.exe", 120).size == (1000, 800)   # not a browser
    assert crop_browser_chrome(Image.new("RGB", (1000, 200)), "chrome.exe", 120).size == (1000, 200)  # too short


def fresh(monkeypatch, fg, grab=lambda rect: Image.new("RGB", (rect[2] - rect[0], rect[3] - rect[1]))):
    monkeypatch.setattr(screen_mod, "foreground", fg if callable(fg) else lambda: fg)
    monkeypatch.setattr(screen_mod, "grab_region", grab)
    return asyncio.run(ScreenWatcher(ignore_pid=7).fresh_image())


def test_fresh_image_returns_the_foreground_app_with_its_cropped_frame(monkeypatch):
    app, img = fresh(monkeypatch, screen_mod.Foreground("chrome.exe", "CoderPad", (0, 0, 1000, 800), 42, 96))
    assert app == "chrome.exe" and img.size == (1000, 800 - 92)      # browser chrome cropped
    app, img = fresh(monkeypatch, screen_mod.Foreground("Code.exe", "main.py", (0, 0, 1000, 800), 42, 96))
    assert app == "Code.exe" and img.size == (1000, 800)


def test_fresh_image_unavailable_results(monkeypatch):
    def boom(*_):
        raise OSError("grab failed")

    assert fresh(monkeypatch, screen_mod.Foreground("chrome.exe", "", (0, 0, 1000, 800), 7)) == ("", None)  # ours
    assert fresh(monkeypatch, screen_mod.Foreground()) == ("", None)                         # no foreground app
    assert fresh(monkeypatch, boom) == ("", None)                                            # foreground() raised
    assert fresh(monkeypatch, screen_mod.Foreground("Code.exe", "", (0, 0, 1000, 800), 42), boom) == ("", None)
    assert fresh(monkeypatch, screen_mod.Foreground("Code.exe", "", (0, 0, 1000, 800), 42),
                 lambda rect: None) == ("Code.exe", None)                                    # window too small


def run_loop(monkeypatch, script):
    """Drive ScreenWatcher._loop through `script` (an exception to raise, or None for a normal refresh).

    Sleep is mocked; once the script is used up it raises CancelledError, which must end the loop.
    """
    events, sleeps = [], []
    steps = iter(script)
    watcher = ScreenWatcher(interval=1.5, ignore_pid=0)
    watcher.snapshot = previous = ScreenSnapshot("Code.exe", "main.py", "def f(): pass")

    async def refresh():
        step = next(steps)
        if step is not None:
            raise step
        return watcher.snapshot  # unchanged snapshot

    async def sleep(seconds):
        sleeps.append(seconds)
        if len(sleeps) == len(script):
            raise asyncio.CancelledError

    monkeypatch.setattr(watcher, "refresh", refresh)
    monkeypatch.setattr(screen_mod.asyncio, "sleep", sleep)
    monkeypatch.setattr(screen_mod, "log_event", lambda kind, **f: events.append((kind, f)))
    with pytest.raises(asyncio.CancelledError):
        asyncio.run(watcher._loop())
    assert watcher.snapshot is previous
    assert sleeps == [1.5] * len(script)
    return events


def test_four_refresh_failures_log_nothing(monkeypatch):
    assert run_loop(monkeypatch, [OSError("grab failed")] * 4) == []


def test_fifth_failure_logs_once_per_streak(monkeypatch):
    events = run_loop(monkeypatch, [RuntimeError("x" * 400)] * 9)
    assert events == [("screen_loop_error", {"failures": 5, "error": ("RuntimeError: " + "x" * 400)[:300]})]


def test_success_resets_the_failure_streak(monkeypatch):
    fail = OSError("grab failed")
    events = run_loop(monkeypatch, [fail] * 4 + [None] + [fail] * 4 + [None] + [fail] * 5 + [None] + [fail] * 6)
    assert events == [("screen_loop_error", {"failures": 5, "error": "OSError: grab failed"})] * 2


def test_cancellation_during_refresh_exits_the_loop(monkeypatch):
    watcher = ScreenWatcher(interval=1.5, ignore_pid=0)

    async def refresh():
        raise asyncio.CancelledError

    async def sleep(seconds):
        raise AssertionError("the loop must not continue after cancellation")

    monkeypatch.setattr(watcher, "refresh", refresh)
    monkeypatch.setattr(screen_mod.asyncio, "sleep", sleep)
    with pytest.raises(asyncio.CancelledError):
        asyncio.run(watcher._loop())
