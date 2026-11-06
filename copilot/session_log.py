"""Per-session record: everything an meeting did, for review and replay afterwards.

logs\\sessions\\<id>\\
  events.jsonl     one JSON object per line: {"ts", "t", "kind", ...fields}
  shot-<n>.png     every screenshot sent to Claude
  place-<n>.png    every placement, cells and window frames drawn on
  speaker.wav  loopback audio, 16 kHz mono (--no-record-audio turns it off)
  user.wav    microphone audio, 16 kHz mono

The supervisor picks the session id (COPILOT_SESSION) per app start and writes its
own events (start, kill and why) into the same file. No keys or tokens are logged.
"""

import json
import os
import threading
import time
from datetime import datetime
from pathlib import Path

import numpy as np

from .logfile import LOGS

SESSIONS = LOGS / "sessions"
RECORD_RATE = 16_000


def new_session_id() -> str:
    return datetime.now().strftime("%Y%m%d-%H%M%S")


class SessionLog:
    def __init__(self, session_id: str | None = None, root: Path = SESSIONS) -> None:
        self.id = session_id or new_session_id()
        self.dir = root / self.id
        self.dir.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()
        self._t0 = time.monotonic()
        self._counters: dict[str, int] = {}

    def event(self, kind: str, **fields) -> None:
        row = {"ts": datetime.now().isoformat(timespec="milliseconds"),
               "t": round(time.monotonic() - self._t0, 3), "kind": kind, **fields}
        line = json.dumps(row, ensure_ascii=False, default=str)
        with self._lock, open(self.dir / "events.jsonl", "a", encoding="utf-8") as f:
            f.write(line + "\n")

    def artifact(self, prefix: str, ext: str) -> Path:
        """A fresh numbered path in the session folder, e.g. shot-3.png."""
        with self._lock:
            n = self._counters[prefix] = self._counters.get(prefix, 0) + 1
        return self.dir / f"{prefix}-{n}.{ext}"


class WavRecorder:
    """Mono int16 audio at any rate -> a mono WAV (16 kHz, or out_rate) that stays in step with wall time.

    Loopback delivers nothing while the call is silent, so a plain append left a 75 s file for 93 s of
    listening and the audio couldn't be aligned with events.jsonl. Gaps over GAP_S are filled with
    silence: file offset = time since the recorder started (logged as a `recording` event). The header
    is rewritten every PATCH_S, so a killed app still leaves a playable file.
    """

    GAP_S = 0.3
    PATCH_S = 1.0  # a killed app leaves at most ~1 s of audio past the header's length

    def __init__(self, path: Path, source_rate: int, out_rate: int = RECORD_RATE, clock=time.monotonic) -> None:
        self._rate = source_rate
        self._out = out_rate  # source_rate keeps the original audio as captured (no resampling)
        self._clock = clock
        self.path = path
        self._f = open(path, "wb")
        self._frames = 0
        self._t0 = clock()
        self._patched = self._t0
        self._header()

    def _header(self) -> None:
        data = self._frames * 2
        self._f.seek(0)
        self._f.write(b"RIFF" + (36 + data).to_bytes(4, "little") + b"WAVEfmt "
                      + (16).to_bytes(4, "little") + (1).to_bytes(2, "little") + (1).to_bytes(2, "little")
                      + self._out.to_bytes(4, "little") + (self._out * 2).to_bytes(4, "little")
                      + (2).to_bytes(2, "little") + (16).to_bytes(2, "little")
                      + b"data" + data.to_bytes(4, "little"))
        self._f.seek(0, 2)

    def write(self, chunk: bytes) -> None:
        samples = np.frombuffer(chunk, dtype=np.int16)
        if self._rate != self._out and samples.size:
            n = max(1, round(samples.size * self._out / self._rate))
            samples = np.interp(np.linspace(0, samples.size - 1, n), np.arange(samples.size),
                                samples.astype(np.float32)).astype(np.int16)
        now = self._clock()
        # this chunk ends now, so it should start at (now - t0) - its length; fill any silence before it
        missing = round((now - self._t0) * self._out) - samples.size - self._frames
        if missing > self.GAP_S * self._out:
            self._f.write(b"\x00\x00" * missing)
            self._frames += missing
        self._f.write(samples.tobytes())
        self._frames += samples.size
        if now - self._patched >= self.PATCH_S:
            self._header()
            self._f.flush()
            self._patched = now

    @property
    def seconds(self) -> float:
        return self._frames / self._out

    def close(self) -> None:
        if not self._f.closed:
            self.write(b"")  # loopback sends nothing while the call is quiet: pad the tail up to now
            self._header()
            self._f.close()


current: SessionLog | None = None


def start(session_id: str | None = None) -> SessionLog:
    global current
    current = SessionLog(session_id or os.environ.get("COPILOT_SESSION"))
    if not session_id and os.environ.get("COPILOT_SESSION_T0"):  # one `t` base with the supervisor's rows
        current._t0 = float(os.environ["COPILOT_SESSION_T0"])
    return current


def log_event(kind: str, **fields) -> None:
    """Record an event in the current session; a no-op when no session is running (tests)."""
    if current is not None:
        try:
            current.event(kind, **fields)
        except OSError:
            pass  # a full disk must not take the meeting down
