"""Local pre-gate for STT turns, so fillers never cost a Claude call.

Short fragments ("Okay.", "Mm-hmm.", "So,") are held for a few seconds and
prefixed to the next turn; if nothing follows, they're dropped. Anything with
a question mark or at least `min_words` words goes straight through; Haiku's
SKIP handles the rest.
"""

import re
import time
from collections.abc import Callable


class QuestionGate:
    def __init__(self, min_words: int = 3, hold_seconds: float = 3.0,
                 clock: Callable[[], float] = time.monotonic) -> None:
        self._min_words = min_words
        self._hold = hold_seconds
        self._clock = clock
        self._held: list[tuple[float, str]] = []

    def push(self, text: str) -> str | None:
        """Returns the text to ask, or None while it's being held."""
        now = self._clock()
        self._held = [(t, s) for t, s in self._held if now - t <= self._hold]
        words = re.findall(r"[\w']+", text)
        if "?" not in text and len(words) < self._min_words:
            self._held.append((now, text))
            return None
        merged = " ".join([*(s for _, s in self._held), text])
        self._held.clear()
        return merged
