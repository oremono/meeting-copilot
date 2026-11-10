"""Code pane: one tab per code block, streamed in place, driven by hotkeys.

QPlainTextEdit plus a line-number gutter (Qt code-editor example) and a
Pygments-driven QSyntaxHighlighter (after qtconsole's PygmentsHighlighter).
"""

import difflib
import re

from pygments import lex
from pygments.lexers import TextLexer, get_lexer_by_name
from pygments.token import Comment, Keyword, Name, Number, Operator, String, Token
from PySide6.QtCore import QRect, QSize, Qt
from PySide6.QtGui import QColor, QFont, QPainter, QSyntaxHighlighter, QTextCharFormat, QTextCursor
from PySide6.QtWidgets import QApplication, QLabel, QPlainTextEdit, QTabWidget, QWidget

from ..cards import Card, CodeBlock
from .panel import ACCENT, MUTED, Panel

_PALETTE = {
    Keyword: "#c792ea", Name.Function: "#82aaff", Name.Class: "#ffcb6b", Name.Builtin: "#89ddff",
    Name.Decorator: "#ffcb6b", String: "#c3e88d", Number: "#f78c6c", Comment: "#6c7a96",
    Operator: "#89ddff",
}
_OUTLINE = re.compile(
    r"^\s*(?:async\s+)?(?:def|class|function|func|fn|public|private|protected|static)\b"
    r"|^\s*(?:#|//)\s*step\s*\d+", re.IGNORECASE)


def outline_lines(code: str) -> list[int]:
    """0-based line numbers of definitions and `# Step N` markers."""
    return [i for i, line in enumerate(code.splitlines()) if _OUTLINE.search(line)]


def unified_diff(old: str, new: str) -> str:
    lines = difflib.unified_diff(old.splitlines(), new.splitlines(), "before", "after", lineterm="", n=2)
    return "\n".join(list(lines)[2:])  # drop the ---/+++ file header


def _lexer(lang: str):
    try:
        return get_lexer_by_name(lang or "text", stripnl=False, ensurenl=False)
    except Exception:
        return TextLexer(stripnl=False, ensurenl=False)


class PygmentsHighlighter(QSyntaxHighlighter):
    """Per-line lexing: cheap enough to re-run on every streamed append."""

    def __init__(self, doc, lang: str) -> None:
        super().__init__(doc)
        self.lexer = _lexer(lang)
        self.diff_mode = False
        self._formats: dict = {}

    def _format(self, ttype) -> QTextCharFormat | None:
        if ttype not in self._formats:
            fmt = None
            t = ttype
            while t is not Token:
                if t in _PALETTE:
                    fmt = QTextCharFormat()
                    fmt.setForeground(QColor(_PALETTE[t]))
                    if t in Comment:
                        fmt.setFontItalic(True)
                    break
                t = t.parent
            self._formats[ttype] = fmt
        return self._formats[ttype]

    def highlightBlock(self, text: str) -> None:
        if self.diff_mode:
            color = {"+": "#1f3d2a", "-": "#4a1f24", "@": "#22283a"}.get(text[:1])
            if color:
                fmt = QTextCharFormat()
                fmt.setBackground(QColor(color))
                self.setFormat(0, len(text), fmt)
            return
        offset = 0
        for ttype, value in lex(text, self.lexer):
            fmt = self._format(ttype)
            if fmt:
                self.setFormat(offset, len(value), fmt)
            offset += len(value)


class _Gutter(QWidget):
    def __init__(self, view: "CodeView") -> None:
        super().__init__(view)
        self.view = view

    def sizeHint(self) -> QSize:
        return QSize(self.view.gutter_width(), 0)

    def paintEvent(self, event) -> None:
        self.view.paint_gutter(event)


class CodeView(QPlainTextEdit):
    def __init__(self, lang: str, font_size: int) -> None:
        super().__init__()
        self.setReadOnly(True)
        self.setLineWrapMode(QPlainTextEdit.NoWrap)
        self.setTextInteractionFlags(Qt.NoTextInteraction)
        self.setStyleSheet("QPlainTextEdit { background: transparent; color: #e6e8ee; border: none; }")
        self.set_font_size(font_size)
        self.code = ""          # full code as streamed
        self.previous = ""      # code this one revises (follow-up), for the diff view
        self.showing_diff = False
        self.follow = True
        self.closed = False
        self.highlighter = PygmentsHighlighter(self.document(), lang)
        self._gutter = _Gutter(self)
        self.blockCountChanged.connect(lambda _n: self.setViewportMargins(self.gutter_width(), 0, 0, 0))
        self.updateRequest.connect(self._update_gutter)
        self.setViewportMargins(self.gutter_width(), 0, 0, 0)

    def set_font_size(self, size: int) -> None:
        font = QFont("Cascadia Mono")
        font.setStyleHint(QFont.Monospace)
        font.setPointSize(size)
        self.setFont(font)

    # content

    def sync(self, block: CodeBlock) -> None:
        """Append whatever streamed since the last sync."""
        if block.code.startswith(self.code) and not self.showing_diff:
            tail = block.code[len(self.code):]
            if tail:
                cursor = QTextCursor(self.document())
                cursor.movePosition(QTextCursor.End)
                cursor.insertText(tail)
        elif not self.showing_diff:
            self.setPlainText(block.code)
        self.code = block.code
        self.closed = block.closed
        if self.follow and not self.showing_diff:
            self.verticalScrollBar().setValue(self.verticalScrollBar().maximum())

    def toggle_diff(self) -> bool:
        if not self.previous:
            return False
        self.showing_diff = not self.showing_diff
        self.highlighter.diff_mode = self.showing_diff
        self.setPlainText(unified_diff(self.previous, self.code) if self.showing_diff else self.code)
        if self.follow and not self.showing_diff:
            self.verticalScrollBar().setValue(self.verticalScrollBar().maximum())
        return True

    # navigation (all pin the view; jump_live, or paging down to the bottom, resumes following)

    def page(self, direction: int) -> None:
        bar = self.verticalScrollBar()
        bar.setValue(bar.value() + direction * max(1, bar.pageStep() - 2))
        self.follow = direction > 0 and bar.value() >= bar.maximum()  # Back + scroll down gets back to live

    def jump_outline(self, direction: int) -> None:
        marks = outline_lines(self.toPlainText())
        top = self.verticalScrollBar().value()
        target = next((m for m in marks if m > top), None) if direction > 0 else \
            next((m for m in reversed(marks) if m < top), None)
        if target is not None:
            self.verticalScrollBar().setValue(target)
            self.follow = False

    def jump_live(self) -> None:
        self.follow = True
        self.verticalScrollBar().setValue(self.verticalScrollBar().maximum())

    # gutter

    def gutter_width(self) -> int:
        digits = len(str(max(1, self.blockCount())))
        return 10 + self.fontMetrics().horizontalAdvance("9") * digits

    def resizeEvent(self, event) -> None:
        super().resizeEvent(event)
        cr = self.contentsRect()
        self._gutter.setGeometry(QRect(cr.left(), cr.top(), self.gutter_width(), cr.height()))

    def _update_gutter(self, rect, dy) -> None:
        if dy:
            self._gutter.scroll(0, dy)
        else:
            self._gutter.update(0, rect.y(), self._gutter.width(), rect.height())

    def paint_gutter(self, event) -> None:
        painter = QPainter(self._gutter)
        painter.setPen(QColor(MUTED))
        block = self.firstVisibleBlock()
        number = block.blockNumber()
        top = round(self.blockBoundingGeometry(block).translated(self.contentOffset()).top())
        height = self.fontMetrics().height()
        while block.isValid() and top <= event.rect().bottom():
            if block.isVisible():
                painter.drawText(0, top, self._gutter.width() - 6, height, Qt.AlignRight, str(number + 1))
            block = block.next()
            top += round(self.blockBoundingRect(block).height())
            number += 1


class CodePane(Panel):
    def __init__(self, font_size: int = 10) -> None:
        super().__init__()
        self.font_size = font_size
        self.tabs = QTabWidget()
        self.tabs.setDocumentMode(True)
        self.tabs.setStyleSheet(
            f"QTabBar::tab {{ color: {MUTED}; background: transparent; padding: 4px 10px; }}"
            f"QTabBar::tab:selected {{ color: #e6e8ee; border-bottom: 2px solid {ACCENT}; }}"
            "QTabWidget::pane { border: none; }")
        self.body.addWidget(self.tabs)
        self.status = QLabel("")
        self.status.setObjectName("status")
        self.status.setMinimumWidth(1)  # long status text must not stop the pane shrinking
        self.body.addWidget(self.status)
        self.views: dict[tuple[int, int, int], CodeView] = {}
        self.collapsed = False   # call on screen: tabs kept, pane hidden
        self.hold_focus = False  # question is about the code on screen: new code must not steal the tab
        self.unseen_tabs = 0
        self.min_width = 320
        self.min_height = 140
        self.tabs.currentChanged.connect(lambda _i: (self.refresh_status(), self.fit()))

    def content_height(self, width: int) -> int:
        view = self.current()
        if view is None:
            return 0
        lines = max(view.blockCount(), 3)
        text_h = lines * view.fontMetrics().lineSpacing() + int(2 * view.document().documentMargin()) + 6
        text_h += view.horizontalScrollBar().sizeHint().height()  # long lines don't wrap
        return (self.chrome_height() + self.tabs.tabBar().sizeHint().height() + text_h
                + self.body.spacing() + self.status.sizeHint().height())

    # cards in

    def sync_card(self, card: Card) -> None:
        seen: set[tuple[int, int, int]] = set()
        for si, section in enumerate(card.sections):
            # a follow-up revises the code of the section right before it, never an older one
            before = [b for b in card.sections[si - 1].blocks if isinstance(b, CodeBlock)] if si else []
            baseline = before[-1].code if before else ""
            for bi, block in enumerate(section.blocks):
                if not isinstance(block, CodeBlock):
                    continue
                key = (card.id, si, bi)
                seen.add(key)
                view = self.views.get(key)
                if view is None:
                    view = CodeView(block.lang, self.font_size)
                    view.previous = baseline if section.followup else ""
                    self.views[key] = view
                    label = f"#{card.id} {section.title or card.label}"[:28]
                    index = self.tabs.addTab(view, label)
                    if self.hold_focus and self.tabs.count() > 1:
                        self.unseen_tabs += 1
                    else:
                        self.tabs.setCurrentIndex(index)
                    # the card now says "code -> pane": new code un-collapses the pane (paths that bypass
                    # the gate, like a screenshot answer, never call set_mode)
                    self.expand()
                view.sync(block)
                if card.state in ("done", "error", "cancelled"):
                    view.closed = True  # a failed or cancelled answer leaves its fence open: not "streaming"
        # views whose block is gone (a reset or re-asked answer) would sit as stale tabs
        orphans = [k for k in self.views if k[0] == card.id and k not in seen]
        for key in orphans:
            view = self.views.pop(key)
            self.tabs.removeTab(self.tabs.indexOf(view))
            view.deleteLater()
        if orphans and not self.views:
            self.hide()
        self.refresh_status()

    def expand(self) -> None:
        """Leave the collapsed (call) state and show the pane if it has code."""
        self.collapsed = False
        if self.views and not self.isVisible():
            self.show()

    def remove_card(self, card: Card) -> None:
        for key in [k for k in self.views if k[0] == card.id]:
            view = self.views.pop(key)
            self.tabs.removeTab(self.tabs.indexOf(view))
            view.deleteLater()
        if not self.views:
            self.hide()

    def set_mode(self, screen_mode: str, kind: str) -> None:
        """From the gate: a call collapses the pane; questions about on-screen code keep the pinned tab."""
        self.collapsed = screen_mode == "call"
        if kind != "none":  # only a question about the on-screen code keeps new code from taking the tab
            self.hold_focus = kind == "explain_screen_code"
        if self.collapsed:
            self.hide()
        elif self.views and not self.isVisible():
            self.show()
        self.refresh_status()

    def pinned_card_id(self) -> int | None:
        view = self.current()
        return next((key[0] for key, v in self.views.items() if v is view), None)

    # hotkey actions

    def current(self) -> CodeView | None:
        return self.tabs.currentWidget()

    def act(self, action: str) -> None:
        view = self.current()
        if action == "code_tab_prev":
            self.tabs.setCurrentIndex(max(0, self.tabs.currentIndex() - 1))
        elif action == "code_tab_next":
            self.tabs.setCurrentIndex(min(self.tabs.count() - 1, self.tabs.currentIndex() + 1))
            self.unseen_tabs = 0
        elif action in ("code_font_up", "code_font_down"):
            self.font_size = max(7, min(24, self.font_size + (1 if action == "code_font_up" else -1)))
            for v in self.views.values():
                v.set_font_size(self.font_size)
            self.fit()
        elif view is None:
            return
        elif action in ("code_page_up", "code_page_down"):
            view.page(-1 if action == "code_page_up" else 1)
        elif action in ("code_outline_prev", "code_outline_next"):
            view.jump_outline(-1 if action == "code_outline_prev" else 1)
        elif action == "code_live":
            view.jump_live()
        elif action == "code_diff":
            view.toggle_diff()
        elif action == "code_copy":
            QApplication.clipboard().setText(view.code)
        self.refresh_status()

    def refresh_status(self) -> None:
        self.unseen_tabs = max(0, min(self.unseen_tabs, self.tabs.count() - 1 - self.tabs.currentIndex()))
        view = self.current()
        if view is None:
            self.status.setText("")
            return
        lines = view.code.count("\n") + (1 if view.code and not view.code.endswith("\n") else 0)
        parts = [f"{lines} lines", "streaming" if not view.closed else "done",
                 "▼ live" if view.follow else "pinned · Ctrl+Alt+E for live"]
        marks = outline_lines(view.code)
        if marks:
            parts.append(f"{len(marks)} outline marks")
        if view.previous:
            parts.append("diff view" if view.showing_diff else "Ctrl+Alt+D for diff")
        if self.unseen_tabs:
            parts.append(f"{self.unseen_tabs} new tab(s) → Ctrl+Alt+]")
        self.status.setText("  ·  ".join(parts))
