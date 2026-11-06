"""Overlay placement decided by Haiku from a screenshot.

The screenshot gets a labelled 12x8 grid (columns A-L, rows 1-8) so the model
can name areas reliably. It returns a cell range per window; the app maps the
ranges onto the screen, keeps the two apart and shrinks each window to fit.
"""

import json
import re
from dataclasses import dataclass

from PIL import Image, ImageDraw, ImageFont

from .llm.protocol import MessageStop, TextDelta, TurnResult, WorkerError

COLS = 12
ROWS = 8
_COL_NAMES = "ABCDEFGHIJKL"

MAX_SIZE = {"cards": (3, 7), "code": (5, 5)}  # (columns, rows) a window's range may span

LAYOUT_PROMPT = f"""You place two small overlay windows on a screenshot of the user's
monitor. Thin red lines divide it into {COLS} columns,
lettered A-L along the top edge, and {ROWS} rows, numbered 1-8 along the left
edge. Each message is a new screenshot; ignore earlier ones.

First look at what is on screen in each region. Then pick areas the user
does NOT need right now: blank space, idle sidebars and navigation lists, empty
margins beside a centred text column, idle apps, browser tabs and toolbars.

The message says which window the user is working in and which cell the
mouse pointer is in. First find where they type: a code editor (code with line
numbers, a cursor, half-written code) or a text input in that window, usually
near the pointer. Keep clear the code lines, the line being typed and the
next ~2 rows below it (new code goes there), and the problem statement. The
rest of the editor's blank space is a GOOD spot: the area right of the
longest code line, and the lower part well below the code. Prefer it, or a
test case / console panel, over tiny strips like toolbars or the taskbar.

Never cover: the question or problem statement; code being written
or a text input being typed in; the main text the user is reading (a chat or call transcript,
a document, an article, an answer); video tiles (other participants or self view);
a screen shared in a call, any part of it, including sidebars inside it;
buttons in use (run, submit, mute, leave). A large area of text is being read,
not empty.

Windows (prefer ranges that touch a screen edge):
- "cards": answer text, 2-{MAX_SIZE['cards'][0]} columns wide, 3-{MAX_SIZE['cards'][1]} rows tall.
- "code": code viewer, 3-{MAX_SIZE['code'][0]} columns wide, 2-{MAX_SIZE['code'][1]} rows tall.
The two ranges must not overlap. If no area is free, pick the least important.

Reply with only this JSON, no prose:
{{"cards": "J1:L6", "cards_covers": "<what is under it now, under 8 words>",
 "code": "A6:D8", "code_covers": "<what is under it now, under 8 words>",
 "reason": "<under 12 words>"}}"""


@dataclass(frozen=True)
class Cells:
    """Inclusive cell range: columns c0..c1, rows r0..r1, all 0-based."""
    c0: int
    r0: int
    c1: int
    r1: int

    @property
    def width(self) -> int:
        return self.c1 - self.c0 + 1

    @property
    def height(self) -> int:
        return self.r1 - self.r0 + 1

    def overlaps(self, other: "Cells") -> bool:
        return not (self.c1 < other.c0 or other.c1 < self.c0 or self.r1 < other.r0 or other.r1 < self.r0)

    def label(self) -> str:
        return f"{_COL_NAMES[self.c0]}{self.r0 + 1}:{_COL_NAMES[self.c1]}{self.r1 + 1}"


@dataclass(frozen=True)
class Placement:
    cards: Cells
    code: Cells
    reason: str = ""
    covers: str = ""  # the model's account of what each window now hides, for the log


_RANGE = re.compile(r"^\s*([A-La-l])\s*([1-8])\s*(?::\s*([A-La-l])\s*([1-8]))?\s*$")


def parse_cells(text: str) -> Cells:
    m = _RANGE.match(text)
    if not m:
        raise ValueError(f"bad cell range {text!r}")
    c0, r0 = _COL_NAMES.index(m.group(1).upper()), int(m.group(2)) - 1
    c1, r1 = (_COL_NAMES.index(m.group(3).upper()), int(m.group(4)) - 1) if m.group(3) else (c0, r0)
    return Cells(min(c0, c1), min(r0, r1), max(c0, c1), max(r0, r1))


def _first_placement_json(text: str) -> dict:
    """The first complete JSON object with "cards" and "code"; replies sometimes add prose or a
    second object after it, so a first-brace-to-last-brace match isn't valid JSON."""
    decoder = json.JSONDecoder()
    for m in re.finditer(r"\{", text):
        try:
            data, _ = decoder.raw_decode(text, m.start())
        except json.JSONDecodeError:
            continue
        if isinstance(data, dict) and "cards" in data and "code" in data:
            return data
    raise ValueError(f"no placement JSON in layout reply: {text[:160]!r}")


def parse_placement(text: str) -> Placement:
    data = _first_placement_json(text)
    cards = limit(parse_cells(data["cards"]), *MAX_SIZE["cards"])
    code = limit(parse_cells(data["code"]), *MAX_SIZE["code"])
    covers = f"cards over {data.get('cards_covers', '?')}; code over {data.get('code_covers', '?')}"
    return Placement(cards, separate(cards, code), str(data.get("reason", "")), covers)


def limit(cells: Cells, max_cols: int, max_rows: int) -> Cells:
    """Shrink an oversized range toward the screen edge it is nearest, so a bad reply can't
    cover most of the screen (windows stretch to their range's width)."""
    c0, c1, r0, r1 = cells.c0, cells.c1, cells.r0, cells.r1
    if c1 - c0 + 1 > max_cols:
        if COLS - 1 - c1 <= c0:  # nearer the right edge (or touching it)
            c0 = c1 - max_cols + 1
        else:
            c1 = c0 + max_cols - 1
    if r1 - r0 + 1 > max_rows:
        if ROWS - 1 - r1 < r0:
            r0 = r1 - max_rows + 1
        else:
            r1 = r0 + max_rows - 1
    return Cells(c0, r0, c1, r1)


def separate(keep: Cells, move: Cells) -> Cells:
    """Trim `move` so it no longer overlaps `keep`, keeping its largest remaining piece."""
    if not keep.overlaps(move):
        return move
    pieces = []
    if move.c0 < keep.c0:
        pieces.append(Cells(move.c0, move.r0, keep.c0 - 1, move.r1))
    if move.c1 > keep.c1:
        pieces.append(Cells(keep.c1 + 1, move.r0, move.c1, move.r1))
    if move.r0 < keep.r0:
        pieces.append(Cells(move.c0, move.r0, move.c1, keep.r0 - 1))
    if move.r1 > keep.r1:
        pieces.append(Cells(move.c0, keep.r1 + 1, move.c1, move.r1))
    if not pieces:
        return move  # fully inside: nothing better to offer, let the app report the overlap
    return max(pieces, key=lambda c: (c.width * c.height, c.width))


def cells_of(rect: tuple[int, int, int, int], screen: tuple[int, int, int, int]) -> Cells | None:
    """Screen rect (x, y, w, h) -> the cells it touches, or None if it's off this screen."""
    sx, sy, sw, sh = screen
    x, y, w, h = rect
    x0, y0, x1, y1 = max(x, sx), max(y, sy), min(x + w, sx + sw) - 1, min(y + h, sy + sh) - 1
    if x0 > x1 or y0 > y1:
        return None
    return Cells((x0 - sx) * COLS // sw, (y0 - sy) * ROWS // sh, (x1 - sx) * COLS // sw, (y1 - sy) * ROWS // sh)


def work_zone(pointer: tuple[int, int], screen: tuple[int, int, int, int]) -> Cells | None:
    """The pointer's cell and one cell around it: where the user is working when they press Back."""
    c = cells_of((pointer[0], pointer[1], 1, 1), screen)
    if c is None:
        return None
    return Cells(max(0, c.c0 - 1), max(0, c.r0 - 1), min(COLS - 1, c.c0 + 1), min(ROWS - 1, c.r0 + 1))


def work_hint(app: str, title: str, window: Cells | None, pointer: Cells | None) -> str:
    parts = []
    if window:
        parts.append(f"The user is working in {app or 'a window'} \"{title[:80]}\", which spans {window.label()}.")
    if pointer:
        parts.append(f"The mouse pointer is in {_COL_NAMES[pointer.c0]}{pointer.r0 + 1}.")
    return " ".join(parts)


def keep_clear(placement: Placement, zone: Cells | None) -> Placement:
    """Trim both windows off the zone around the pointer, whatever the model replied."""
    if zone is None:
        return placement
    cards = separate(zone, placement.cards)
    code = separate(cards, separate(zone, placement.code))
    return Placement(cards, code, placement.reason, placement.covers)


def inside(rect: tuple[int, int, int, int], area: tuple[int, int, int, int]) -> tuple[int, int, int, int]:
    """Shift (and if needed shrink) rect into area, e.g. the screen minus the taskbar."""
    x, y, w, h = rect
    ax, ay, aw, ah = area
    w, h = min(w, aw), min(h, ah)
    return min(max(x, ax), ax + aw - w), min(max(y, ay), ay + ah - h), w, h


def to_rect(cells: Cells, screen: tuple[int, int, int, int], margin: int = 8) -> tuple[int, int, int, int]:
    """Cell range -> (x, y, w, h) on a screen given as (x, y, w, h), inset by margin."""
    sx, sy, sw, sh = screen
    x0 = sx + cells.c0 * sw // COLS
    x1 = sx + (cells.c1 + 1) * sw // COLS
    y0 = sy + cells.r0 * sh // ROWS
    y1 = sy + (cells.r1 + 1) * sh // ROWS
    return x0 + margin, y0 + margin, x1 - x0 - 2 * margin, y1 - y0 - 2 * margin


def draw_grid(img: Image.Image) -> Image.Image:
    """Thin see-through lines, letters along the top edge and numbers along the left edge only:
    a label in every cell hid the very content the model has to judge."""
    base = img.convert("RGBA")
    layer = Image.new("RGBA", base.size, (0, 0, 0, 0))
    d = ImageDraw.Draw(layer)
    w, h = base.size
    try:
        font = ImageFont.truetype("arialbd.ttf", max(12, h // 55))
    except OSError:
        font = ImageFont.load_default()
    line = (255, 40, 40, 150)
    for c in range(1, COLS):
        d.line([(c * w // COLS, 0), (c * w // COLS, h)], fill=line, width=1)
    for r in range(1, ROWS):
        d.line([(0, r * h // ROWS), (w, r * h // ROWS)], fill=line, width=1)

    def tag(x: int, y: int, text: str) -> None:
        box = d.textbbox((x, y), text, font=font)
        d.rectangle((box[0] - 3, box[1] - 2, box[2] + 3, box[3] + 2), fill=(255, 40, 40, 235))
        d.text((x, y), text, fill="white", font=font)

    for c in range(COLS):
        tag(c * w // COLS + w // COLS // 2 - 5, 2, _COL_NAMES[c])
    for r in range(ROWS):
        tag(3, r * h // ROWS + h // ROWS // 2 - 8, str(r + 1))
    return Image.alpha_composite(base, layer).convert("RGB")


def annotate(grid: Image.Image, placement: Placement, windows: dict[str, tuple[int, int, int, int]],
             screen: tuple[int, int, int, int]) -> Image.Image:
    """The gridded screenshot with the chosen cell ranges (thin) and the windows' actual frames (thick)
    drawn on: the overlay is excluded from capture, so no screenshot can show where it went."""
    out = grid.copy()
    d = ImageDraw.Draw(out)
    w, h = out.size
    sx, sy, sw, sh = screen
    colors = {"cards": (0, 220, 255), "code": (255, 210, 0)}
    for name, cells in (("cards", placement.cards), ("code", placement.code)):
        box = (cells.c0 * w // COLS, cells.r0 * h // ROWS, (cells.c1 + 1) * w // COLS, (cells.r1 + 1) * h // ROWS)
        d.rectangle(box, outline=colors[name], width=2)
    for name, (x, y, ww, wh) in windows.items():
        box = ((x - sx) * w / sw, (y - sy) * h / sh, (x - sx + ww) * w / sw, (y - sy + wh) * h / sh)
        d.rectangle(box, outline=colors[name], width=6)
        d.text((box[0] + 8, box[1] + 8), name, fill=colors[name])
    return out


async def propose(worker, grid_png: bytes, hint: str = "") -> Placement:
    """One layout turn on the dedicated layout worker; priority "now" supersedes a stale request."""
    turn = await worker.send(f"Place the two windows on this screenshot. {hint}".strip(), [grid_png],
                             priority=None if worker.is_free else "now")
    text = []
    async for ev in turn:
        if isinstance(ev, TextDelta):
            text.append(ev.text)
        elif isinstance(ev, MessageStop):
            break
        elif isinstance(ev, TurnResult) and not ev.ok:
            raise RuntimeError(ev.error)
        elif isinstance(ev, WorkerError):
            raise RuntimeError(ev.message)
    return parse_placement("".join(text))
