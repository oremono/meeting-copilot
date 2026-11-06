import os

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest  # noqa: E402
from PIL import Image  # noqa: E402
from PySide6.QtWidgets import QApplication  # noqa: E402

from copilot.cards import Card, CodeBlock, Section, TextBlock  # noqa: E402
from copilot.layout import (COLS, ROWS, Cells, Placement, cells_of, draw_grid, keep_clear, limit, parse_cells,  # noqa: E402
                            parse_placement, separate, to_rect, work_hint, work_zone)
from copilot.ui.code_pane import CodePane  # noqa: E402
from copilot.ui.overlay import CardsWindow  # noqa: E402


@pytest.fixture(scope="module")
def app():
    return QApplication.instance() or QApplication([])


def test_parse_cells():
    assert parse_cells("J1:L6") == Cells(9, 0, 11, 5)
    assert parse_cells("l6:j1") == Cells(9, 0, 11, 5)  # reversed and lowercase
    assert parse_cells("C3") == Cells(2, 2, 2, 2)
    with pytest.raises(ValueError):
        parse_cells("M1:N2")


def test_parse_placement_tolerates_prose_and_fences():
    reply = ('Sure.\n```json\n{"cards": "J1:L6", "cards_covers": "idle sidebar", "code": "A6:E8", '
             '"code_covers": "blank margin", "reason": "empty bottom"}\n```')
    p = parse_placement(reply)
    assert p.cards.label() == "J1:L6" and p.code.label() == "A6:E8" and p.reason == "empty bottom"
    assert p.covers == "cards over idle sidebar; code over blank margin"
    with pytest.raises(ValueError):
        parse_placement("I can't see the screen")


def test_oversized_ranges_shrink_toward_their_nearest_edge():
    # the reply that covered a chat: code E1:L8 (8 columns, full height)
    p = parse_placement('{"cards": "A1:B8", "code": "E1:L8"}')
    assert p.code.label() == "H1:L5" and p.cards.label() == "A1:B7"
    assert limit(Cells(0, 0, 7, 2), 5, 5) == Cells(0, 0, 4, 2)      # nearer the left edge: keep the left
    assert limit(Cells(3, 3, 11, 7), 5, 5) == Cells(7, 3, 11, 7)    # touches the right and bottom
    assert limit(Cells(9, 0, 11, 5), 3, 7) == Cells(9, 0, 11, 5)    # within limits: unchanged


def test_overlapping_code_is_trimmed_to_largest_free_piece():
    cards = Cells(9, 0, 11, 5)               # J1:L6
    code = Cells(6, 4, 11, 7)                # G5:L8 overlaps cards' bottom-left
    fixed = separate(cards, code)
    assert not fixed.overlaps(cards)
    assert fixed == Cells(6, 6, 11, 7)       # G7:L8, wider than the G5:I8 piece
    assert separate(cards, Cells(0, 0, 3, 3)) == Cells(0, 0, 3, 3)


def test_to_rect_maps_cells_onto_screen():
    screen = (0, 0, 2560, 1440)
    assert to_rect(Cells(0, 0, COLS - 1, ROWS - 1), screen, margin=0) == screen
    assert to_rect(Cells(9, 0, 11, 5), screen, margin=8) == (1928, 8, 624, 1064)
    assert to_rect(Cells(0, 0, 0, 0), (-1920, 0, 1920, 1080), margin=0) == (-1920, 0, 160, 135)


def test_draw_grid_keeps_size():
    img = Image.new("RGB", (1568, 882), "white")
    assert draw_grid(img).size == img.size


def text_card(n_lines: int) -> Card:
    card = Card(question="q", title="Title", state="done")
    card.sections = [Section("Title", blocks=[TextBlock("\n\n".join(f"Line {i}" for i in range(n_lines)))])]
    return card


def test_cards_window_height_follows_content(app):
    win = CardsWindow(show_all=True)  # stacks every card
    win.set_slot((100, 50, 400, 900))
    empty_h = win.height()
    win.add_card(text_card(2))
    win.fit()
    short_h = win.height()
    win.add_card(text_card(12))
    win.fit()
    tall_h = win.height()
    assert empty_h < short_h < tall_h <= 900
    assert (win.x(), win.y(), win.width()) == (100, 50, 400)
    for _ in range(10):
        win.add_card(text_card(12))
    win.fit()
    assert win.height() == 900  # capped by the slot; the list scrolls


def test_code_pane_height_follows_code_and_slot(app):
    pane = CodePane()
    pane.set_slot((0, 0, 600, 700))
    card = Card(question="q", title="Code", state="done")
    block = CodeBlock("python", "x = 1\n" * 5, closed=True)
    card.sections = [Section("Code", blocks=[block])]
    pane.sync_card(card)
    pane.fit()
    small = pane.height()
    block.code = "x = 1\n" * 200
    pane.sync_card(card)
    pane.fit()
    assert small < pane.height() == 700
    pane.set_slot((0, 0, 200, 700))
    assert pane.width() == pane.min_width  # shrinks, but not below readable


def test_cells_of_and_work_zone():
    screen = (0, 0, 2048, 1152)
    assert cells_of((1024, 0, 1024, 1152), screen) == Cells(6, 0, 11, 7)      # right half
    assert cells_of((-500, -500, 600, 600), screen) == Cells(0, 0, 0, 0)       # clipped to the screen
    assert cells_of((3000, 0, 10, 10), screen) is None                         # another monitor
    assert work_zone((1300, 500), screen) == Cells(6, 2, 8, 4)                 # pointer in H4: G3:I5
    assert work_zone((5, 5), screen) == Cells(0, 0, 1, 1)                      # clamped at the corner


def test_keep_clear_moves_windows_off_the_pointer():
    p = Placement(cards=Cells(9, 0, 11, 6), code=Cells(5, 3, 9, 7))          # J1:L7 and F4:J8
    zone = Cells(8, 2, 10, 4)                                                  # pointer in J4
    kept = keep_clear(p, zone)
    assert not kept.cards.overlaps(zone) and not kept.code.overlaps(zone) and not kept.code.overlaps(kept.cards)
    assert keep_clear(p, None) == p


def test_work_hint_names_window_and_pointer():
    hint = work_hint("chrome.exe", "Two Sum - LeetCode", Cells(0, 0, 11, 7), Cells(8, 3, 8, 3))
    assert hint == ('The user is working in chrome.exe "Two Sum - LeetCode", which spans A1:L8. '
                    'The mouse pointer is in I4.')


def test_parse_placement_takes_the_first_complete_object():
    reply = ('{"cards": "A7:C8", "code": "H7:L8", "reason": "console"}\n\n'
             'Note: {"alternative": "J1:L3"} if the console is in use.')
    p = parse_placement(reply)
    assert p.cards.label() == "A7:C8" and p.code.label() == "H7:L8"
    assert parse_placement('{"x": 1} then {"cards": "J1:L6", "code": "A6:E8"}').cards.label() == "J1:L6"


def test_inside_keeps_windows_above_the_taskbar():
    from copilot.layout import inside
    area = (0, 0, 2048, 1104)                                   # 1152 minus a 48 px taskbar
    assert inside((8, 1016, 666, 128), area) == (8, 976, 666, 128)
    assert inside((100, 100, 300, 200), area) == (100, 100, 300, 200)
