from PIL import Image

from copilot.screen_context import OcrLine, crop_browser_chrome, order_lines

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
