"""Card model and the streaming answer parser.

Answers follow the protocol in copilot/llm/prompt.py: an optional exact `SKIP`,
otherwise one or more `@@NEW <title>` / `@@CONT <title>` header lines, each
followed by markdown text and fenced code.
"""

import itertools
import re
from dataclasses import dataclass, field

# parser segments


@dataclass(frozen=True)
class Skip:
    pass


@dataclass(frozen=True)
class Header:
    kind: str  # "NEW" | "CONT"
    title: str
    ref: int | None = None  # card id a CONT builds on ("@@CONT #4 title")


@dataclass(frozen=True)
class Text:
    text: str


@dataclass(frozen=True)
class CodeOpen:
    lang: str


@dataclass(frozen=True)
class Code:
    text: str


@dataclass(frozen=True)
class CodeClose:
    pass


Segment = Skip | Header | Text | CodeOpen | Code | CodeClose

_HEADER = re.compile(r"@@\s*(NEW|CONT)\b[:\s]*(?:#(\d+)[:\s]*)?(.*)", re.IGNORECASE)


class AnswerParser:
    """Incremental: feed() text deltas, then finish() once at message_stop.

    Text is emitted as soon as a partial line can no longer turn into a header,
    a code fence or a leading SKIP, so the overlay streams smoothly.
    """

    def __init__(self) -> None:
        self._buf = ""
        self._committed = False  # part of the current line was already emitted
        self._in_code = False
        self._started = False
        self.skipped = False

    def feed(self, chunk: str) -> list[Segment]:
        out: list[Segment] = []
        if self.skipped:
            return out
        self._buf += chunk
        while "\n" in self._buf and not self.skipped:
            line, self._buf = self._buf.split("\n", 1)
            self._line(line, out, newline=True)
        if self._buf and not self.skipped:
            self._partial(out)
        return out

    def finish(self) -> list[Segment]:
        out: list[Segment] = []
        if self.skipped:
            return out
        if self._buf:
            self._line(self._buf, out, newline=False)
            self._buf = ""
        if self._in_code:
            self._in_code = False
            out.append(CodeClose())
        return out

    def _body(self, text: str) -> Segment:
        return Code(text) if self._in_code else Text(text)

    def _line(self, line: str, out: list[Segment], newline: bool) -> None:
        tail = "\n" if newline else ""
        if self._committed:
            self._committed = False
            out.append(self._body(line + tail))
            return
        s = line.strip()
        if not self._started:
            if not s:
                return
            if s.upper() == "SKIP":
                self.skipped = True
                out.append(Skip())
                return
            self._started = True
        if self._in_code:
            if s.startswith("```"):
                self._in_code = False
                out.append(CodeClose())
            else:
                out.append(Code(line + tail))
            return
        m = _HEADER.match(s)
        if m:
            ref = int(m.group(2)) if m.group(2) else None
            out.append(Header(m.group(1).upper(), m.group(3).strip(), ref))
        elif s.startswith("```"):
            self._in_code = True
            out.append(CodeOpen(s[3:].strip()))
        else:
            out.append(Text(line + tail))

    def _partial(self, out: list[Segment]) -> None:
        if self._committed:
            out.append(self._body(self._buf))
            self._buf = ""
            return
        s = self._buf.lstrip()
        if not self._started:
            if "SKIP".startswith(s.upper()) or s.upper().startswith("SKIP"):
                return
            self._started = True
        if self._in_code:
            hold = "```".startswith(s) or s.startswith("```")
        else:
            hold = any(p.startswith(s) or s.startswith(p) for p in ("@@", "```"))
        if not hold:
            out.append(self._body(self._buf))
            self._buf = ""
            self._committed = True


# card model

_card_ids = itertools.count(1)


@dataclass
class TextBlock:
    text: str = ""


@dataclass
class CodeBlock:
    lang: str = ""
    code: str = ""
    closed: bool = False

    @property
    def line_count(self) -> int:
        return self.code.count("\n") + (0 if self.code.endswith("\n") or not self.code else 1)


@dataclass(eq=False)
class Section:
    title: str
    followup: bool = False
    blocks: list[TextBlock | CodeBlock] = field(default_factory=list)

    def add_text(self, text: str) -> None:
        if self.blocks and isinstance(self.blocks[-1], TextBlock):
            self.blocks[-1].text += text
        else:
            self.blocks.append(TextBlock(text))

    def open_code(self, lang: str) -> None:
        self.blocks.append(CodeBlock(lang))

    def add_code(self, text: str) -> None:
        if not self.blocks or not isinstance(self.blocks[-1], CodeBlock) or self.blocks[-1].closed:
            self.blocks.append(CodeBlock())
        self.blocks[-1].code += text

    def close_code(self) -> None:
        if self.blocks and isinstance(self.blocks[-1], CodeBlock):
            self.blocks[-1].closed = True

    def plain_text(self) -> str:
        return "".join(b.text for b in self.blocks if isinstance(b, TextBlock))


@dataclass(eq=False)
class Card:
    question: str
    id: int = field(default_factory=lambda: next(_card_ids))
    title: str = ""
    state: str = "queued"  # queued | answering | done | skipped | cancelled | error
    sections: list[Section] = field(default_factory=list)
    worker: str | None = None
    worker_generation: int = 0
    error: str = ""
    followup_of: int | None = None  # any follow-up's parent id: usually merges into it (@@CONT) unseen

    @property
    def label(self) -> str:
        """The title of the newest revision with text: after a @@CONT the gate and Recent still saw the first
        title (card 9 "SearchUsers race condition" held a different snippet)."""
        newest = next((s.title for s in reversed(self.sections) if s.followup and s.title and s.blocks), "")
        return newest or self.title or self.question

    def _current(self) -> Section | None:
        """The newest section with content: a @@CONT revision replaces the answer on screen.
        Code counts — a code-only answer is still the current revision."""
        return next((s for s in reversed(self.sections) if s.blocks), None)

    def first_line(self) -> str:
        section = self._current()
        for line in (section.plain_text().splitlines() if section else ()):
            line = line.strip(" -*#")
            if line:
                return line
        for block in (section.blocks if section else ()):  # a code-only answer: preview its first code line
            if isinstance(block, CodeBlock):
                for line in block.code.splitlines():
                    if line.strip():
                        return line.strip()
        return ""

    def answer_text(self) -> str:
        section = self._current()
        if section is None:
            return ""
        text = section.plain_text()
        if text.strip():
            return text
        return "".join(block.code for block in section.blocks if isinstance(block, CodeBlock))


def card_words(raw: str) -> int:
    """Words in a model reply as the user reads them: `@@NEW`/`@@CONT` header lines and fenced code
    blocks (an unclosed fence runs to the end) don't count. A reply of several cards counts them together."""
    in_code, words = False, 0
    for line in raw.splitlines():
        stripped = line.strip()
        if stripped.startswith("```"):
            in_code = not in_code
        elif not in_code and not stripped.startswith("@@"):
            words += len(stripped.split())
    return words
