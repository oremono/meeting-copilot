import asyncio
import os

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest  # noqa: E402
from PySide6.QtWidgets import QApplication  # noqa: E402
from test_dispatcher import Clock, FakeWorker, settle  # noqa: E402

from copilot.cards import Card, CodeBlock, Section, TextBlock  # noqa: E402
from copilot.dispatcher import Dispatcher  # noqa: E402
from copilot.llm.protocol import WorkerError  # noqa: E402
from copilot.ui.code_pane import CodePane, outline_lines, unified_diff  # noqa: E402
from copilot.ui.hotkeys import parse  # noqa: E402
from copilot.ui.overlay import CardsWindow, section_markdown  # noqa: E402

CODE_V1 = "def is_pal(s):\n    t = s[::-1]\n    return s == t\n"
CODE_V2 = "def is_pal(s):\n    # Step 1: two pointers\n    l, r = 0, len(s) - 1\n    return True\n"


@pytest.fixture(scope="module")
def app():
    return QApplication.instance() or QApplication([])


def palindrome_card() -> Card:
    card = Card(question="palindrome", title="Palindrome", state="done")
    main = Section("Palindrome", blocks=[TextBlock("Reverse and compare.\n---\n"),
                                         CodeBlock("python", CODE_V1, closed=True)])
    follow = Section("In place", followup=True, blocks=[TextBlock("Two pointers."),
                                                        CodeBlock("python", CODE_V2, closed=False)])
    card.sections = [main, follow]
    return card


def test_section_markdown_points_code_to_pane_and_drops_rules():
    md = section_markdown(palindrome_card().sections[0])
    assert "code → pane · 3 lines" in md and "---" not in md and "def is_pal" not in md


def test_cards_window_renders_thread(app):
    win = CardsWindow(compact=False)  # stacked thread view
    card = palindrome_card()
    win.add_card(card)
    w = win.widgets[card.id]
    assert len(w.section_labels) == 2
    assert w.section_labels[1].text().startswith("**↳ In place**")
    card.sections.pop()
    win.update_card(card)
    assert len(w.section_labels) == 1
    win.remove_card(card)
    assert card.id not in win.widgets


def test_code_pane_streams_and_diffs(app):
    pane = CodePane()
    card = palindrome_card()
    streaming = card.sections[1].blocks[1]
    full = streaming.code
    streaming.code = full[:20]
    pane.sync_card(card)
    assert pane.tabs.count() == 2
    view = pane.current()
    assert view.toPlainText() == full[:20]
    streaming.code = full
    streaming.closed = True
    pane.sync_card(card)
    assert view.toPlainText() == full and view.closed
    assert view.previous == CODE_V1
    assert view.toggle_diff() and view.toPlainText().startswith("@@")
    assert view.toggle_diff() and view.toPlainText() == full
    pane.act("code_page_up")
    assert not view.follow
    pane.act("code_live")
    assert view.follow
    pane.remove_card(card)
    assert pane.tabs.count() == 0


def test_code_pane_baseline_is_the_immediately_preceding_section(app):
    pane = CodePane()
    card = Card(question="q", title="t", state="done")
    card.sections = [
        Section("first", followup=True, blocks=[CodeBlock("python", "a = 1\n", closed=True),
                                                CodeBlock("python", "b = 2\n", closed=True)]),
        Section("talk", followup=True, blocks=[TextBlock("No code here.")]),
        Section("again", followup=True, blocks=[CodeBlock("python", "c = 3\n", closed=True)]),
        Section("more", followup=True, blocks=[CodeBlock("python", "d = 4\n", closed=True),
                                               CodeBlock("python", "e = 5\n", closed=True)]),
        Section("plain", blocks=[CodeBlock("python", "f = 6\n", closed=True)]),
    ]
    pane.sync_card(card)
    baseline = {key[1:]: view.previous for key, view in pane.views.items()}
    assert baseline[(0, 0)] == baseline[(0, 1)] == ""         # first section: nothing before it
    assert baseline[(2, 0)] == ""                             # text-only predecessor: no older code leaks
    assert baseline[(3, 0)] == baseline[(3, 1)] == "c = 3\n"  # not advanced within the section
    assert baseline[(4, 0)] == ""                             # not a follow-up
    pane.close()


def test_code_pane_baseline_empty_last_predecessor_block(app):
    pane = CodePane()
    card = Card(question="q", title="t", state="done")
    card.sections = [
        Section("first", blocks=[CodeBlock("python", "a = 1\n", closed=True),
                                 CodeBlock("python", "", closed=True)]),
        Section("next", followup=True, blocks=[CodeBlock("python", "b = 2\n", closed=True)]),
    ]
    pane.sync_card(card)
    assert pane.views[(card.id, 1, 0)].previous == ""        # the empty block is still the last one
    pane.close()


def test_outline_and_diff_helpers():
    assert outline_lines(CODE_V2) == [0, 1]
    diff = unified_diff(CODE_V1, CODE_V2)
    assert "+    # Step 1: two pointers" in diff and "-    t = s[::-1]" in diff


def test_hotkey_parse():
    assert parse("ctrl+alt+s") == (0x3, ord("S"))
    assert parse("ctrl+alt+shift+c") == (0x7, ord("C"))
    assert parse("ctrl+alt+pagedown") == (0x3, 0x22)
    assert parse("ctrl+alt+=") == (0x3, 0xBB)
    with pytest.raises(ValueError):
        parse("ctrl+alt+nope")


def test_supervisor_hotkeys_do_not_clash_with_app():
    from copilot.main import HOTKEYS as APP_HOTKEYS
    from copilot.supervisor import HOTKEYS as SUPERVISOR_HOTKEYS
    app = {parse(s) for specs in APP_HOTKEYS.values() for s in ([specs] if isinstance(specs, str) else specs)}
    assert not app & {parse(s) for s in SUPERVISOR_HOTKEYS.values()}


@pytest.mark.parametrize("title, text", [
    ("How would you design a distributed rate limiter for a public API at scale", "Token bucket per key."),
    ("Tokens", "See https://example.com/a/very/long/path/that/does/not/break/anywhere/at/all/ok and "
               "ConcurrentHashMapWithAVeryLongIdentifierName.computeIfAbsent"),
    ("Inline", "Call `redis.call('INCRBY', KEYS[1], ARGV[1]) and redis.call('PEXPIRE', KEYS[1], ARGV[2])`."),
])
def test_cards_never_wider_than_the_window(app, title, text):
    from PySide6.QtCore import Qt
    from PySide6.QtGui import QTextDocument
    from PySide6.QtWidgets import QLabel
    win = CardsWindow()
    card = Card(question="q", title=title, state="done")
    card.sections = [Section("s", blocks=[TextBlock(text)])]
    win.add_card(card)
    win.set_slot((0, 0, 300, 600))
    win.show()
    app.processEvents()
    assert win.scroll.widget().width() <= win.scroll.viewport().width()
    for label in win.widgets[card.id].findChildren(QLabel):
        doc = QTextDocument()
        doc.setDefaultFont(label.font())
        doc.setDocumentMargin(0)
        (doc.setMarkdown if label.textFormat() == Qt.MarkdownText else doc.setHtml)(label.text())
        doc.setTextWidth(label.contentsRect().width())
        assert doc.idealWidth() <= label.contentsRect().width() + 1
    win.close()


def test_new_cards_only_scroll_when_already_at_the_bottom(app):
    win = CardsWindow(show_all=True)  # stacks every card
    win.set_slot((0, 0, 400, 300))
    win.show()

    def settle():
        for _ in range(5):
            app.processEvents()

    def card(i):
        c = Card(question=f"q{i}", title=f"Question {i}", state="done")
        c.sections = [Section("s", blocks=[TextBlock("\n\n".join(f"line {n}" for n in range(8)))])]
        return c

    for i in range(6):
        win.add_card(card(i))
    win.fit()  # the app fits after every card (UIListener)
    settle()
    bar = win.scroll.verticalScrollBar()
    assert bar.maximum() > 0 and bar.value() == bar.maximum()     # following while at the bottom

    bar.setValue(0)                                               # the user scrolls up to read
    win.add_card(card(6))
    win.fit()
    settle()
    assert bar.value() == 0                                       # not yanked down

    bar.setValue(bar.maximum())                                   # back at the bottom
    win.add_card(card(7))
    win.fit()
    settle()
    assert bar.value() == bar.maximum()                           # follows again
    win.close()


def test_only_the_active_card_is_shown(app):
    win = CardsWindow()
    first, second = Card(question="q1", title="First", state="done"), Card(question="q2", title="Second", state="done")
    for c in (first, second):
        c.sections = [Section("s", blocks=[TextBlock("Say: one line.")])]
        win.add_card(c)
    assert win.active_id == second.id
    assert win.widgets[second.id].isVisibleTo(win) and not win.widgets[first.id].isVisibleTo(win)

    first.sections.append(Section("follow-up", followup=True, blocks=[TextBlock("Say: a new angle.")]))
    win.update_card(first)                                   # new content on the older card brings it back
    assert win.active_id == first.id and not win.widgets[second.id].isVisibleTo(win)

    second.state = "done"
    win.update_card(second)                                  # a state change alone doesn't steal focus
    assert win.active_id == first.id

    win.remove_card(first)                                   # dismissing shows the previous card
    assert win.active_id == second.id and win.widgets[second.id].isVisibleTo(win)


def test_compact_cards_keep_say_and_key_and_revise_in_place(app):
    win = CardsWindow()
    card = Card(question="q", title="Max frequency", state="done")
    card.sections = [Section("first", blocks=[TextBlock(
        "Say: maxFreq only ever grows.\nDo: shrink while len - maxFreq > k\nKey: O(n) time\n- point one")])]
    win.add_card(card)
    w = win.widgets[card.id]
    first = w.section_labels[0].text()
    assert "#### maxFreq only ever grows." in first and "**Key** · O(n) time" in first
    assert "shrink while" not in first and "point one" not in first      # Do and points fold away

    card.sections.append(Section("Why not decrement", followup=True,
                                 blocks=[TextBlock("Say: a stale maxFreq never makes a window wrongly valid.")]))
    win.update_card(card)
    assert len(w.section_labels) == 1                                     # revised in place, not stacked
    assert "stale maxFreq" in w.section_labels[0].text() and "only ever grows" not in w.section_labels[0].text()
    assert "updated ×1" in w.header.text()

    plain = Card(question="q2", title="Off format", state="done")
    plain.sections = [Section("s", blocks=[TextBlock("Just a sentence without labels.")])]
    win.add_card(plain)
    assert "Just a sentence without labels." in win.widgets[plain.id].section_labels[0].text()


def test_compact_card_keeps_last_filled_answer_over_empty_cont(app):
    win = CardsWindow()
    empty = Card(question="q0", title="Empty", state="queued")
    win.add_card(empty)                                                   # no sections yet: still valid
    assert win.widgets[empty.id].section_labels == []

    card = Card(question="q", title="Kept", state="answering")
    card.sections = [Section("first", blocks=[TextBlock("Say: the first answer.")])]
    win.add_card(card)
    w = win.widgets[card.id]
    card.sections.append(Section("cont", followup=True))
    card.sections.append(Section("cont2", followup=True, blocks=[TextBlock(""), CodeBlock("python", "")]))
    win.update_card(card)                                                 # empty @@CONT sections don't blank it
    assert len(w.section_labels) == 1 and "the first answer." in w.section_labels[0].text()
    assert "updated ×2" in w.header.text()

    card.sections[2].blocks[0].text = "Say: the revision."
    win.update_card(card)                                                 # streamed content replaces it
    assert "the revision." in w.section_labels[0].text() and "first answer" not in w.section_labels[0].text()

    card.sections.append(Section("code", followup=True, blocks=[CodeBlock("python", CODE_V1, closed=True)]))
    win.update_card(card)                                                 # code-only content counts as filled
    assert "code → pane · 3 lines" in w.section_labels[0].text() and "revision" not in w.section_labels[0].text()

    blank = Card(question="q2", title="Blank", state="answering")
    blank.sections = [Section("s"), Section("cont", followup=True)]
    win.add_card(blank)                                                   # nothing filled: the initial section shows
    assert len(win.widgets[blank.id].section_labels) == 1


def test_two_streaming_cards_do_not_flap(app):
    win = CardsWindow()
    older = Card(question="q1", title="Older", state="answering")
    older.sections = [Section("s", blocks=[TextBlock("Say: first.")])]
    win.add_card(older)
    newer = Card(question="q2", title="Newer", state="answering")
    win.add_card(newer)                                       # a brand-new card becomes active
    assert win.active_id == newer.id
    newer.sections = [Section("s", blocks=[TextBlock("Say: hi")])]
    win.update_card(newer)
    older.sections[0].blocks[0].text += " More streamed text."
    win.update_card(older)                                    # plain growth on a background card: no takeover
    assert win.active_id == newer.id
    older.sections.append(Section("cont", followup=True))
    win.update_card(older)                                    # an empty follow-up section: nothing to read yet
    assert win.active_id == newer.id
    older.sections[1].blocks.append(TextBlock("Say: the follow-up."))
    win.update_card(older)                                    # the followed thread's first content takes over
    assert win.active_id == older.id
    older.sections[1].blocks[0].text += " and more"
    newer.sections[0].blocks[0].text += " there"
    win.update_card(older)
    win.update_card(newer)                                    # the CONT revision stays visible
    assert win.active_id == older.id
    late = Card(question="q3", title="Late", state="queued")
    win.add_card(late)
    win.add_card(Card(question="q4", title="Newest", state="queued"))
    late.sections = [Section("s", blocks=[TextBlock("Say: late answer.")])]
    win.update_card(late)                                     # a late answer's first content still shows
    assert win.active_id == late.id


def code_card(code=CODE_V1, state="done") -> Card:
    card = Card(question="q", title="Code", state=state)
    card.sections = [Section("s", blocks=[TextBlock("Say: see pane."), CodeBlock("python", code, closed=False)])]
    return card


def test_new_code_uncollapses_the_pane(app):
    pane = CodePane()
    pane.sync_card(code_card())
    assert pane.isVisible()
    pane.set_mode("call", "concept")
    assert pane.collapsed and not pane.isVisible()
    pane.sync_card(code_card())                               # e.g. a screenshot answer: no set_mode on that path
    assert not pane.collapsed and pane.isVisible()
    pane.set_mode("call", "concept")
    pane.expand()                                             # the app's explicit way out
    assert pane.isVisible()
    pane.close()


def test_hold_focus_clears_on_other_kinds(app):
    pane = CodePane()
    pane.set_mode("code", "explain_screen_code")
    assert pane.hold_focus
    pane.set_mode("code", "none")                             # small talk keeps it
    assert pane.hold_focus
    pane.set_mode("code", "concept")
    assert not pane.hold_focus


def test_orphan_code_tabs_go_and_failed_code_is_not_streaming(app):
    pane = CodePane()
    card = palindrome_card()
    pane.sync_card(card)
    assert pane.tabs.count() == 2
    card.sections.pop()                                       # a reset / re-asked follow-up
    pane.sync_card(card)
    assert pane.tabs.count() == 1 and set(pane.views) == {(card.id, 0, 1)}
    failed = code_card(state="error")
    pane.sync_card(failed)
    assert pane.current().closed and "streaming" not in pane.status.text()
    pane.close()


def test_code_paging_down_to_the_bottom_resumes_live(app):
    pane = CodePane()
    pane.set_slot((0, 0, 400, 200))
    pane.sync_card(code_card("".join(f"x{i} = {i}\n" for i in range(80)), state="answering"))
    app.processEvents()
    view = pane.current()
    pane.act("code_page_up")
    assert not view.follow
    for _ in range(40):
        pane.act("code_page_down")
        if view.follow:
            break
    assert view.follow and "live" in pane.status.text()
    pane.close()


def test_unseen_tabs_count_and_diff_scroll(app):
    pane = CodePane()
    pane.sync_card(code_card())
    pane.set_mode("code", "explain_screen_code")
    pane.sync_card(code_card())
    pane.sync_card(code_card())
    assert pane.unseen_tabs == 2
    pane.tabs.setCurrentIndex(2)                              # a direct tab click on the last tab
    assert pane.unseen_tabs == 0
    pane.close()
    view = palindrome_card()
    pane2 = CodePane()
    pane2.sync_card(view)
    v = pane2.current()
    assert v.toggle_diff()
    v.verticalScrollBar().setValue(0)
    v.sync(view.sections[1].blocks[1])                        # streaming while the diff shows
    assert v.verticalScrollBar().value() == 0
    pane2.close()


def test_capture_exclusion_fails_closed(app, monkeypatch):
    win = CardsWindow()
    win.set_slot((0, 0, 300, 200))
    failures = []
    win.on_capture_failed = failures.append
    monkeypatch.setattr(win, "exclude_from_capture", lambda: False)
    win.show()
    assert not win.isVisible() and failures                   # never shown unexcluded
    monkeypatch.setattr(win, "exclude_from_capture", lambda: True)
    win.show()
    assert win.isVisible()
    calls = []
    monkeypatch.setattr(win, "exclude_from_capture", lambda: calls.append(win.isVisible()) or True)
    win.set_click_through(True)                               # the recreated window is excluded before it shows
    assert win.isVisible() and calls and calls[0] is False
    monkeypatch.setattr(win, "exclude_from_capture", lambda: False)
    win.set_click_through(False)
    assert not win.isVisible() and len(failures) == 2
    win.close()


def test_close_button_sits_top_right_and_asks_to_quit(app):                # retro fix 7
    win = CardsWindow()
    win.set_slot((10, 10, 470, 400))
    win.show()
    app.processEvents()
    button = win.close_button
    assert button.text() == "×" and button.width() == button.height() <= 20
    status_row = win.body.itemAt(0).layout()                              # first row: status + the button
    assert status_row.indexOf(win.status) == 0 and status_row.indexOf(button) == 1
    frame_w = win.frame.width()
    assert button.mapTo(win.frame, button.rect().topRight()).x() > frame_w - 30
    assert button.mapTo(win.frame, button.rect().topLeft()).y() < 20
    asked = []
    win.close_requested.connect(lambda: asked.append(1))
    button.click()
    assert asked == [1]
    win.close()


def test_close_button_keeps_content_height_and_dragging(app):
    from PySide6.QtCore import QEvent, QPointF, Qt
    from PySide6.QtGui import QMouseEvent
    win = CardsWindow()
    win.set_slot((10, 10, 470, 400))
    win.show()
    app.processEvents()
    # an empty window is as tall as before: chrome plus one status row (the button adds no row)
    row = max(win.status.sizeHint().height(), win.close_button.height())
    assert win.close_button.height() <= 16                                 # about one line of the status text
    assert win.content_height(470) == win.chrome_height() + row
    card = palindrome_card()
    win.add_card(card)
    assert win.content_height(470) > win.chrome_height() + row            # a card still adds its own height
    # dragging by the status row still moves the panel
    start = win.frameGeometry().topLeft()

    def ev(kind, x, y, buttons):
        return QMouseEvent(kind, QPointF(5, 5), QPointF(x, y), Qt.LeftButton, buttons, Qt.NoModifier)

    win.mousePressEvent(ev(QEvent.MouseButtonPress, start.x() + 5, start.y() + 5, Qt.LeftButton))
    win.mouseMoveEvent(ev(QEvent.MouseMove, start.x() + 65, start.y() + 45, Qt.LeftButton))
    win.mouseReleaseEvent(ev(QEvent.MouseButtonRelease, start.x() + 65, start.y() + 45, Qt.NoButton))
    assert (win.x(), win.y()) == (70, 50)
    win.close()


def test_drag_sticks_through_fit(app):
    from PySide6.QtCore import QEvent, QPointF, Qt
    from PySide6.QtGui import QMouseEvent
    win = CardsWindow()
    win.set_slot((10, 10, 300, 200))
    win.show()
    app.processEvents()

    def ev(kind, x, y, buttons):
        return QMouseEvent(kind, QPointF(5, 5), QPointF(x, y), Qt.LeftButton, buttons, Qt.NoModifier)

    start = win.frameGeometry().topLeft()
    win.mousePressEvent(ev(QEvent.MouseButtonPress, start.x() + 5, start.y() + 5, Qt.LeftButton))
    win.mouseMoveEvent(ev(QEvent.MouseMove, start.x() + 105, start.y() + 55, Qt.LeftButton))
    win.mouseReleaseEvent(ev(QEvent.MouseButtonRelease, start.x() + 105, start.y() + 55, Qt.NoButton))
    moved = (win.x(), win.y())
    assert moved != (10, 10)
    win.fit()                                                 # the next streamed chunk
    assert (win.x(), win.y()) == moved and win.slot[2:] == (300, 200)
    win.close()


def test_drag_survives_streaming_fit(app):
    from PySide6.QtCore import QEvent, QPointF, Qt
    from PySide6.QtGui import QMouseEvent
    win = CardsWindow()
    win.set_slot((10, 10, 300, 200))
    win.show()
    app.processEvents()

    def ev(kind, x, y, buttons):
        return QMouseEvent(kind, QPointF(5, 5), QPointF(x, y), Qt.LeftButton, buttons, Qt.NoModifier)

    start = win.frameGeometry().topLeft()
    empty_height = win.height()
    win.mousePressEvent(ev(QEvent.MouseButtonPress, start.x() + 5, start.y() + 5, Qt.LeftButton))
    win.mouseMoveEvent(ev(QEvent.MouseMove, start.x() + 105, start.y() + 55, Qt.LeftButton))
    moved = (win.x(), win.y())
    assert moved == (110, 60)
    win.add_card(palindrome_card())                           # a chunk streams in mid-drag
    win.fit()
    assert (win.x(), win.y()) == moved                        # not snapped back to the slot
    assert empty_height < win.height() <= 200 and win.width() == 300
    win.mouseReleaseEvent(ev(QEvent.MouseButtonRelease, start.x() + 105, start.y() + 55, Qt.NoButton))
    assert win.slot == (110, 60, 300, 200)
    win.fit()
    assert (win.x(), win.y()) == moved and win.slot[2:] == (300, 200)
    win.close()


class WindowListener:
    """Dispatcher callbacks straight into a CardsWindow, like main's bridge without the 60 ms coalescing."""

    def __init__(self, win: CardsWindow) -> None:
        self.win = win

    def card_added(self, card: Card) -> None:
        self.win.add_card(card)

    def card_updated(self, card: Card) -> None:
        self.win.update_card(card)

    def card_removed(self, card: Card) -> None:
        self.win.remove_card(card)


async def routed_followup(win: CardsWindow):
    """An answered parent on worker A, then a gate-routed follow-up of it that A is about to answer."""
    a, b = FakeWorker("A"), FakeWorker("B")
    d = Dispatcher([a, b], WindowListener(win), clock=Clock())
    parent = await d.ask("How would you design a rate limiter?")
    await settle()
    a.answer("@@NEW Rate limiter\nSay: token bucket.")
    await settle()
    follow = await d.ask_routed("What about bursts?", parent=parent)
    await settle()
    return d, a, parent, follow


def test_routed_followup_placeholder_does_not_hide_its_parent(app):          # CASE-04-02
    async def body():
        win = CardsWindow()
        d, a, parent, follow = await routed_followup(win)
        assert follow.followup_of == parent.id and follow in d.cards and d.inflight[0] is follow
        assert win.active_id == parent.id                                     # the empty placeholder stays behind
        assert win.widgets[parent.id].isVisibleTo(win) and not win.widgets[follow.id].isVisibleTo(win)
        a.say("@@CONT Bursts\n")
        await settle()
        assert follow not in d.cards and follow.id not in win.widgets         # merged: no orphan placeholder
        assert win.active_id == parent.id
        a.answer("Say: allow a burst bucket.")
        await settle()
        assert win.active_id == parent.id and win.widgets[parent.id].isVisibleTo(win)
        assert "allow a burst bucket." in win.widgets[parent.id].section_labels[0].text()
        assert d.inflight is None and not d.busy
    asyncio.run(body())


def test_routed_followup_answered_as_its_own_card_shows(app):
    async def body():
        win = CardsWindow()
        d, a, parent, follow = await routed_followup(win)
        await d.dismiss(parent)                                               # no parent left: it answers as NEW
        assert not win.widgets[follow.id].isVisibleTo(win)
        a.answer("@@NEW Bursts\nSay: allow a burst bucket.")
        await settle()
        assert follow in d.cards and win.active_id == follow.id and win.widgets[follow.id].isVisibleTo(win)
        assert "allow a burst bucket." in win.widgets[follow.id].section_labels[0].text()

        again = await d.ask_routed("And across regions?", parent=follow)
        await settle()
        assert win.active_id == follow.id
        a.answer("@@CONT Regions\nSay: one bucket per region.\n@@NEW Sharding\nSay: shard by user id.")
        await settle()
        assert again.id not in win.widgets                                    # merged into its parent
        sharding = d.cards[-1]
        assert sharding.label == "Sharding" and win.active_id == sharding.id  # a second @@NEW is a visible card
        assert "one bucket per region." in win.widgets[follow.id].section_labels[0].text()
    asyncio.run(body())


def test_routed_followup_error_is_not_hidden(app):
    async def body():
        win = CardsWindow()
        d, a, parent, follow = await routed_followup(win)
        a.pending.popleft().put(WorkerError("claude exited with code 1"))
        await settle()
        assert follow.state == "error" and win.active_id == follow.id and win.widgets[follow.id].isVisibleTo(win)
        win.remove_card(follow)                                               # dismissing it shows the parent again
        assert win.active_id == parent.id
    asyncio.run(body())


async def heuristic_followup(win: CardsWindow):
    """An answered parent on worker A, then a typed follow-up the cue heuristics thread into it (no gate)."""
    a, b = FakeWorker("A"), FakeWorker("B")
    clock = Clock()
    d = Dispatcher([a, b], WindowListener(win), clock=clock)
    parent = await d.ask("How would you design a rate limiter?")
    await settle()
    a.answer("@@NEW Rate limiter\nSay: token bucket.")
    await settle()
    clock.now += 12                                                           # past combine, inside follow-up
    follow = await d.ask("What about bursts?")
    await settle()
    return d, a, parent, follow


def test_heuristic_followup_placeholder_does_not_hide_its_parent(app):       # verify-04-02
    async def body():
        win = CardsWindow()
        d, a, parent, follow = await heuristic_followup(win)
        assert follow.followup_of == parent.id and follow in d.cards and d.inflight[0] is follow
        assert win.active_id == parent.id                                     # the empty placeholder stays behind
        assert win.widgets[parent.id].isVisibleTo(win) and not win.widgets[follow.id].isVisibleTo(win)
        a.say("@@CONT Bursts\n")
        await settle()
        assert follow not in d.cards and follow.id not in win.widgets         # merged: no orphan placeholder
        a.answer("Say: allow a burst bucket.")
        await settle()
        assert win.active_id == parent.id and win.widgets[parent.id].isVisibleTo(win)
        assert "allow a burst bucket." in win.widgets[parent.id].section_labels[0].text()
        assert d.inflight is None and not d.busy
    asyncio.run(body())


def test_heuristic_followup_answered_as_its_own_card_shows(app):
    async def body():
        win = CardsWindow()
        d, a, parent, follow = await heuristic_followup(win)
        assert not win.widgets[follow.id].isVisibleTo(win)
        a.answer("@@NEW Bursts\nSay: allow a burst bucket.")
        await settle()
        assert follow in d.cards and win.active_id == follow.id and win.widgets[follow.id].isVisibleTo(win)
        assert "allow a burst bucket." in win.widgets[follow.id].section_labels[0].text()
    asyncio.run(body())


def test_plain_ask_still_activates_immediately(app):
    async def body():
        win = CardsWindow()
        d, a, parent, follow = await heuristic_followup(win)
        a.answer("@@CONT Bursts\nSay: allow a burst bucket.")
        await settle()
        fresh = await d.ask("Tell me about your last project.")               # no cue: a new, unparented card
        await settle()
        assert fresh.followup_of is None and win.active_id == fresh.id
    asyncio.run(body())


def test_followup_placeholder_without_a_shown_parent_activates(app):
    win = CardsWindow()
    orphan = Card(question="q", followup_of=10**6)                            # its parent is not on screen
    win.add_card(orphan)
    assert win.active_id == orphan.id
    hidden = Card(question="q2", followup_of=orphan.id)
    win.add_card(hidden)
    assert win.active_id == orphan.id and not win.widgets[hidden.id].isVisibleTo(win)
    win.remove_card(hidden)                                                   # dismissing it unseen is safe
    assert win.active_id == orphan.id and hidden.id not in win.widgets
