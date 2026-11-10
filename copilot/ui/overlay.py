"""Cards window: one card per question, follow-ups threaded inside their parent."""

import re

from PySide6.QtCore import Qt, Signal
from PySide6.QtWidgets import QFrame, QHBoxLayout, QLabel, QPushButton, QScrollArea, QVBoxLayout, QWidget

from ..cards import Card, CodeBlock, Section
from .panel import ACCENT, ERR, MUTED, OK, WARN, Panel

_STATE_COLOR = {"queued": MUTED, "answering": ACCENT, "done": OK, "error": ERR, "cancelled": MUTED}
_RULE = re.compile(r"^\s*([-*_]\s*){3,}$", re.MULTILINE)
_LONG_TOKEN = re.compile(r"\S{24,}")
_BREAK_AFTER = set("/._-,:=")
_ZWSP = "​"
CLOSE_SIZE = 14  # the close button is a small square in the status row (about one line of its text)
CLOSE_GAP = 6


def soft_wrap(text: str, every: int = 16) -> str:
    """Give long unbreakable tokens (URLs, identifiers, code) zero-width break points so they wrap
    instead of widening the card past the window. Never next to markdown punctuation."""
    def breakable(token: str) -> str:
        out, run = [], 0
        for i, ch in enumerate(token):
            out.append(ch)
            run += 1
            nxt = token[i + 1] if i + 1 < len(token) else ""
            if nxt.isalnum() and (ch in _BREAK_AFTER or (ch.isalnum() and run >= every)):
                out.append(_ZWSP)
                run = 0
        return "".join(out)
    return _LONG_TOKEN.sub(lambda m: breakable(m.group(0)), text)


_LABEL = re.compile(r"^[ \t]*(?:\*\*)?(Say|Do|Key)(?:\*\*)?[ \t]*:[ \t]*(?:\*\*)?[ \t]*(.*)$", re.MULTILINE)


def _label(m: re.Match) -> str:
    """The next-move card's lines: what to say reads largest, Do/Key get a bold label."""
    kind, text = m.group(1), m.group(2).strip()
    if kind == "Say":
        return f"\n#### {text}\n"
    return f"\n**{kind}** · {text}\n"


def _compact(text: str) -> str:
    """Keep only what to say and the one key fact; Do lines, points and prose fold away (code is in the
    pane anyway). Text without Say/Key lines (an off-format answer) is kept whole."""
    lines = text.splitlines()
    keep = [ln for ln in lines if (m := _LABEL.match(ln)) and m.group(1) in ("Say", "Key")]
    return "\n".join(keep) if keep else text


def section_markdown(section: Section, compact: bool = False) -> str:
    parts = []
    for block in section.blocks:
        if isinstance(block, CodeBlock):
            state = "" if block.closed else ", streaming"
            parts.append(f"\n`code → pane · {block.line_count} lines{state}`\n")
        else:
            text = _RULE.sub("", block.text)
            parts.append(_LABEL.sub(_label, _compact(text) if compact else text))
    return soft_wrap("".join(parts).strip())


class CardWidget(QFrame):
    def __init__(self, card: Card, compact: bool = False) -> None:
        super().__init__()
        # compact: Say/Key lines only, and a follow-up REVISES the card (only its newest section shows,
        # marked "updated") instead of stacking another answer under it
        self.compact = compact
        self.setObjectName("card")
        layout = QVBoxLayout(self)
        layout.setContentsMargins(10, 6, 6, 8)
        layout.setSpacing(4)
        self.header = QLabel()
        self.header.setTextFormat(Qt.RichText)
        self.header.setWordWrap(True)  # a long question title must wrap, not widen every card
        self.header.setMinimumWidth(1)
        layout.addWidget(self.header)
        self.sections_box = QVBoxLayout()
        self.sections_box.setSpacing(6)
        layout.addLayout(self.sections_box)
        self.section_labels: list[QLabel] = []
        self.content_size = 0  # total text and code
        self.filled_sections = 0  # sections with any text or code: grows on first content or a filled follow-up
        self.refresh(card)

    def refresh(self, card: Card) -> None:
        self.content_size = sum(len(b.code) if isinstance(b, CodeBlock) else len(getattr(b, "text", ""))
                                for s in card.sections for b in s.blocks) + len(card.sections)
        filled = [s for s in card.sections
                  if any(b.code if isinstance(b, CodeBlock) else getattr(b, "text", "") for b in s.blocks)]
        self.filled_sections = len(filled)
        color = _STATE_COLOR.get(card.state, MUTED)
        self.setStyleSheet(f"QFrame#card {{ border-left: 3px solid {color}; background: rgba(255,255,255,8);"
                           f" border-radius: 6px; }}")
        title = soft_wrap(card.label).replace("<", "&lt;")
        meta = card.state if card.state != "done" else ""
        # compact keeps the newest filled answer: an empty @@CONT section doesn't blank it
        shown = (filled[-1:] or card.sections[:1]) if self.compact else card.sections
        if self.compact and len(card.sections) > 1:
            meta = f"updated ×{len(card.sections) - 1}" + (f" · {meta}" if meta else "")
        if card.error:
            meta = f"error: {card.error[:120]}".replace("<", "&lt;")
        self.header.setText(
            f"<span style='color:{MUTED}'>#{card.id}</span> <b>{title}</b> "
            f"<span style='color:{WARN if card.error else MUTED}; font-size:9pt'>{meta}</span>")
        while len(self.section_labels) < len(shown):
            label = QLabel()
            label.setTextFormat(Qt.MarkdownText)
            label.setWordWrap(True)
            label.setMinimumWidth(1)  # the card follows the window width; long text wraps instead
            label.setTextInteractionFlags(Qt.NoTextInteraction)
            self.sections_box.addWidget(label)
            self.section_labels.append(label)
        while len(self.section_labels) > len(shown):
            self.section_labels.pop().deleteLater()
        for label, section in zip(self.section_labels, shown):
            text = section_markdown(section, compact=self.compact)
            if section.followup:
                text = f"**↳ {section.title}**\n\n{text}"
                label.setStyleSheet(f"QLabel {{ border-left: 2px solid {ACCENT}; padding-left: 8px; }}")
            else:
                label.setStyleSheet("")
            label.setText(text)


class CardsWindow(Panel):
    close_requested = Signal()  # the "×" was clicked: the app quits (and a supervisor with it)

    def __init__(self, show_all: bool = False, compact: bool = True) -> None:
        super().__init__()
        # only the active card is shown (the newest, or an older one that just got a follow-up);
        # the rest are hidden, so nothing competes for a two-second glance. show_all=True stacks them.
        self.show_all = show_all
        self.compact = compact  # Say/Key only, follow-ups revise the card in place (see CardWidget)
        self._recency: list[int] = []  # card ids, most recently active last
        self.status = QLabel("starting…")
        self.status.setObjectName("status")
        self.status.setWordWrap(True)  # placement notices are long; wrap rather than widen the window
        self.status.setMinimumWidth(1)
        # the close button shares the status row (top right), so it never overlaps a card and the content
        # height needs no extra row; the click-through panel only takes the click once Ctrl+Alt+T turned it off
        self.close_button = QPushButton("×")
        self.close_button.setObjectName("close")
        self.close_button.setFixedSize(CLOSE_SIZE, CLOSE_SIZE)
        self.close_button.setCursor(Qt.PointingHandCursor)
        self.close_button.setFocusPolicy(Qt.NoFocus)
        self.close_button.setToolTip("Close: quit the app and the supervisor (like Ctrl+Alt+Shift+Q)")
        self.close_button.clicked.connect(self.close_requested)
        top = QHBoxLayout()
        top.setSpacing(CLOSE_GAP)
        top.addWidget(self.status, 1)
        top.addWidget(self.close_button, 0, Qt.AlignTop)
        self.body.addLayout(top)
        self.hearing = QLabel("")  # live transcript of the turn in progress
        self.hearing.setWordWrap(True)
        self.hearing.setMinimumWidth(1)
        self.hearing.setStyleSheet(f"QLabel {{ color: {ACCENT}; font-style: italic; }}")
        self.hearing.hide()
        self.body.addWidget(self.hearing)
        self.scroll = QScrollArea()
        self.scroll.setWidgetResizable(True)
        self.scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        inner = QWidget()
        self.list = QVBoxLayout(inner)
        self.list.setContentsMargins(0, 0, 4, 0)
        self.list.setSpacing(8)
        self.list.addStretch(1)
        self.scroll.setWidget(inner)
        self.body.addWidget(self.scroll)
        self.widgets: dict[int, CardWidget] = {}
        # follow new content only while the view is at the bottom; scrolling up to read stops it,
        # scrolling back to the bottom resumes it (new cards no longer yank the view down)
        self.follow = True
        bar = self.scroll.verticalScrollBar()
        bar.rangeChanged.connect(self._on_range)
        bar.valueChanged.connect(self._on_scrolled)

    def add_card(self, card: Card) -> None:
        w = CardWidget(card, compact=self.compact)
        self.widgets[card.id] = w
        self.list.addWidget(w)
        # a follow-up (routed or heuristic) stays behind its parent while it is empty: it usually merges into the parent
        # (@@CONT) within a second or two, and an empty card in front hid the answer the user was reading
        if card.followup_of in self.widgets and not w.filled_sections and not card.error:
            w.setVisible(self.show_all)
            return
        self._activate(card.id)

    def update_card(self, card: Card) -> None:
        w = self.widgets.get(card.id)
        if w is None:
            return
        before = w.filled_sections
        w.refresh(card)
        # an older card takes over only on its first content (a late answer) or a follow-up section's first
        # content, not on every streamed chunk: two answers streaming at once must not swap the card each flush.
        # A follow-up never shown yet (see add_card) also shows on an error: a failure must not stay hidden
        unseen_error = card.error and card.id not in self._recency
        if (w.filled_sections > before or unseen_error) and self.active_id != card.id:
            self._activate(card.id)

    def remove_card(self, card: Card) -> None:
        w = self.widgets.pop(card.id, None)
        if w:
            w.deleteLater()
        if card.id in self._recency:
            self._recency.remove(card.id)
        if self._recency:
            self._activate(self._recency[-1])  # dismissing the active card shows the previous one

    @property
    def active_id(self) -> int | None:
        return self._recency[-1] if self._recency else None

    def _activate(self, card_id: int) -> None:
        if card_id in self._recency:
            self._recency.remove(card_id)
        self._recency.append(card_id)
        for wid, w in self.widgets.items():
            w.setVisible(self.show_all or wid == card_id)
        self.fit()  # a shorter active card must shrink the window, or it sits under empty space

    def content_height(self, width: int) -> int:
        m = self.body.contentsMargins()
        inner_w = width - m.left() - m.right() - 2 - 4 - 8  # border, list margin, scrollbar
        shown = [w for wid, w in self.widgets.items() if self.show_all or wid == self.active_id]
        heights = [w.heightForWidth(inner_w) if w.hasHeightForWidth() else w.sizeHint().height()
                   for w in shown]
        list_h = sum(heights) + self.list.spacing() * max(0, len(heights) - 1)
        status_w = inner_w - CLOSE_SIZE - CLOSE_GAP  # the status label shares its row with the close button
        status_h = max(self.status.heightForWidth(status_w), self.status.sizeHint().height(), CLOSE_SIZE)
        hearing_h = self.body.spacing() + self.hearing.heightForWidth(inner_w) if self.hearing.text() else 0
        return (self.chrome_height() + status_h + hearing_h
                + (self.body.spacing() + list_h + 4 if heights else 0))

    def set_hearing(self, text: str) -> None:
        self.hearing.setText(f"hearing: {text[-300:]}" if text else "")
        self.hearing.setVisible(bool(text))
        self.fit()

    def scroll_page(self, direction: int) -> None:
        bar = self.scroll.verticalScrollBar()
        bar.setValue(bar.value() + direction * int(bar.pageStep() * 0.8))
        self.follow = bar.value() >= bar.maximum()

    def _on_range(self, _min: int, maximum: int) -> None:
        if self.follow:
            self.scroll.verticalScrollBar().setValue(maximum)

    def _on_scrolled(self, value: int) -> None:
        bar = self.scroll.verticalScrollBar()
        if bar.maximum() > 0:  # a range change alone (content grew) must not decide this
            self.follow = value >= bar.maximum() - 4
