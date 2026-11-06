"""Rolling log of who said what, for the gate's context packet."""

import time
from collections import deque
from collections.abc import Callable, Iterable
from dataclasses import dataclass


@dataclass(frozen=True)
class Utterance:
    at: float  # monotonic seconds
    speaker: str  # "speaker" | "user"
    text: str


class Transcript:
    def __init__(self, window_seconds: float = 90.0, clock: Callable[[], float] = time.monotonic) -> None:
        self.window = window_seconds
        self._clock = clock
        self._items: deque[Utterance] = deque()

    def add(self, speaker: str, text: str, at: float | None = None) -> Utterance:
        """`at` = when the words arrived (default now); a turn added late still lands in spoken order."""
        u = Utterance(self._clock() if at is None else at, speaker, text)
        i = len(self._items)
        while i and self._items[i - 1].at > u.at:
            i -= 1
        self._items.insert(i, u)
        self._trim()
        return u

    def recent(self, exclude: Utterance | None = None) -> list[dict]:
        """Last window of utterances as packet rows, with times relative to now (negative = ago)."""
        self._trim()
        now = self._clock()
        return [{"t": round(u.at - now, 1), "speaker": u.speaker, "text": u.text}
                for u in self._items if u is not exclude]

    def clear(self, keep: Iterable[Utterance] = ()) -> int:
        """A new meeting phase starts: forget the old lines (the ones in `keep` stay, in spoken order).
        Returns how many lines were dropped."""
        kept = sorted(keep, key=lambda u: u.at)
        dropped = len(self._items) - sum(1 for u in kept if u in self._items)
        self._items = deque(kept)
        return dropped

    def seconds_since_last(self, speaker: str, before: Utterance | None = None) -> float | None:
        for u in reversed(self._items):
            if u is not before and u.speaker == speaker and (before is None or u.at <= before.at):
                return round((before.at if before else self._clock()) - u.at, 1)
        return None

    def _trim(self) -> None:
        cutoff = self._clock() - self.window
        while self._items and self._items[0].at < cutoff:
            self._items.popleft()
