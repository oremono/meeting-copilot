"""Speech-to-text provider interface, so Deepgram can be swapped for a Whisper fallback."""

import asyncio
from collections.abc import Callable
from typing import Protocol

from ..audio.capture import AudioFormat


class STTProvider(Protocol):
    on_partial: Callable[[str], None] | None  # live text of the turn so far
    on_final: Callable[[str], None] | None    # a finished turn (end of speech)
    on_error: Callable[[str], None] | None

    async def run(self, audio: asyncio.Queue[bytes], fmt: AudioFormat) -> None:
        """Stream until cancelled, reconnecting on network errors; returns (after on_error) only when
        the provider refuses the credentials, since retrying can't fix that."""
