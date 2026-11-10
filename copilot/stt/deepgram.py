"""Deepgram live streaming (Nova-3) over a raw websocket: PCM in, turns out.

A turn closes on `speech_final` (endpointing) or, as a backstop, on
`UtteranceEnd` (word-gap based, so background noise can't hold it open).
"""

import asyncio
import json
import time
import traceback
from collections.abc import Callable
from urllib.parse import urlencode

import websockets
from websockets.exceptions import InvalidStatus

from ..audio.capture import AudioFormat
from ..session_log import log_event

URL = "wss://api.deepgram.com/v1/listen"
# Nova-3 keyterm prompting (up to ~100 terms) biases recognition toward words an meeting uses,
# which accented speech otherwise turns into near-homophones ("hash map" -> "has map")
MEETING_KEYTERMS = [
    "LeetCode", "hash map", "hash set", "linked list", "binary search", "binary tree", "BFS", "DFS",
    "dynamic programming", "recursion", "memoization", "sliding window", "two pointers", "heap", "stack",
    "queue", "graph", "time complexity", "space complexity", "Big O", "O of n", "O of log n", "edge case",
    "array", "substring", "palindrome", "anagram", "API", "REST", "microservices", "load balancer",
    "database", "SQL", "NoSQL", "PostgreSQL", "MongoDB", "Redis", "Kafka", "Kubernetes", "Docker", "AWS",
    "caching", "sharding", "rate limiter", "system design", "scalability", "latency", "throughput",
    "React", "Node.js", "TypeScript", "JavaScript", "Python", "Java", "C++", "Spring Boot", "Django",
    "object-oriented", "polymorphism", "inheritance", "multithreading", "concurrency", "deadlock",
    "findOne", "bulkWrite", "$nin", "Claude", "Cursor",
]
KEEPALIVE_AFTER = 3.0  # loopback sends nothing during silence; Deepgram closes after ~10 s idle
BACKLOG_KEEP_S = 1.0  # on a reconnect, audio queued during the outage is dropped down to this tail
CLOSE_TIMEOUT_S = 2.0  # stop() must not hang on a half-dead socket's close handshake
FATAL_STATUS = (401, 402, 403)  # bad or revoked key, no credit: retrying can't help


class StreamError(Exception):
    """Deepgram sent an in-stream {"type":"Error"} message (quota/auth mid-session), not a close status."""

    def __init__(self, code: int | None, description: str) -> None:
        super().__init__(f"Deepgram Error {code}: {description}")
        self.code = code
        self.description = description


class TurnAssembler:
    """Deepgram messages -> ("partial", text) / ("final", text) events."""

    def __init__(self) -> None:
        self._parts: list[str] = []
        self._interim = ""  # latest not-yet-final words, kept so a stream drop doesn't lose them
        self.shown = ""  # the last partial handed out (what the "hearing:" line shows)

    def handle(self, msg: dict) -> list[tuple[str, str]]:
        kind = msg.get("type")
        if kind == "Results":
            alts = msg.get("channel", {}).get("alternatives") or [{}]
            text = (alts[0].get("transcript") or "").strip()
            if msg.get("is_final"):
                self._interim = ""
                if text:
                    self._parts.append(text)
                if msg.get("speech_final"):
                    return self._flush() or self._settle()
                return self._partial(" ".join(self._parts)) if text else self._settle()
            self._interim = text
            if text:
                return self._partial(" ".join([*self._parts, text]))
            return self._settle()
        if kind == "UtteranceEnd":
            return self._flush() or self._settle()
        return []

    def flush_partial(self) -> list[tuple[str, str]]:
        """Words not yet closed by speech_final (the last interim too), when the stream ends."""
        if self._interim:
            self._parts.append(self._interim)
            self._interim = ""
        return self._flush()

    def _partial(self, text: str) -> list[tuple[str, str]]:
        self.shown = text
        return [("partial", text)]

    def _settle(self) -> list[tuple[str, str]]:
        """Nothing new heard: take interim words that never became final off the "hearing:" line,
        once (an empty partial clears it)."""
        text = " ".join(self._parts)
        return self._partial(text) if text != self.shown else []

    def _flush(self) -> list[tuple[str, str]]:
        if not self._parts:
            return []
        text, self._parts = " ".join(self._parts), []
        self.shown = ""  # the final takes the "hearing:" line down (main clears it on a question)
        return [("final", text)]


class DeepgramSTT:
    def __init__(self, api_key: str, *, model: str = "nova-3", language: str = "en",
                 endpointing_ms: int = 500, utterance_end_ms: int = 1000,
                 keyterms: list[str] = (), name: str = "stt") -> None:
        self._key = api_key
        self.name = name  # "speaker" / "user" in the session log
        self._params = {
            "model": model, "language": language, "encoding": "linear16", "channels": 1,
            "interim_results": "true", "smart_format": "true", "punctuate": "true",
            "endpointing": endpointing_ms, "utterance_end_ms": utterance_end_ms, "vad_events": "true",
        }
        self._keyterms = list(keyterms)
        self.on_partial: Callable[[str], None] | None = None
        self.on_final: Callable[[str], None] | None = None
        self.on_error: Callable[[str], None] | None = None

    def url(self, fmt: AudioFormat) -> str:
        query = urlencode({**self._params, "sample_rate": fmt.sample_rate})
        for term in self._keyterms:
            query += "&" + urlencode({"keyterm": term})
        return f"{URL}?{query}"

    async def run(self, audio: asyncio.Queue[bytes], fmt: AudioFormat) -> None:
        backoff, attempt = 1.0, 0
        while True:
            attempt += 1
            t0 = time.monotonic()
            try:
                await self._session(audio, fmt, attempt)
                # the server closed cleanly: still a dropped stream, so report it and back off
                # (an immediate reconnect could spin without a word)
                raise ConnectionError("server closed the stream")
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # network drop, auth error, server close
                status = (exc.response.status_code if isinstance(exc, InvalidStatus)
                          else exc.code if isinstance(exc, StreamError) else None)
                if status in FATAL_STATUS:  # say so once and stop, rather than a notice every few seconds
                    log_event("stt_fatal", stream=self.name, status=status, attempt=attempt)
                    self._emit(self.on_error,
                               f"Deepgram ({self.name}) refused the key (HTTP {status}): {self.name} "
                               "speech-to-text is off. Fix DEEPGRAM_API_KEY and restart listening.")
                    return
                up = time.monotonic() - t0
                if up > 30:
                    backoff, attempt = 1.0, 1  # it had been working: retry quickly, count fresh
                log_event("stt_drop", stream=self.name, error=f"{type(exc).__name__}: {exc}"[:300],
                          uptime_s=round(up, 1), retry_in_s=backoff)
                self._emit(self.on_error, f"Deepgram ({self.name}): {type(exc).__name__}: {exc}"[:200])
                await asyncio.sleep(backoff)
                backoff = min(backoff * 2, 15.0)

    async def _session(self, audio: asyncio.Queue[bytes], fmt: AudioFormat, attempt: int = 1) -> None:
        async with websockets.connect(self.url(fmt), additional_headers={"Authorization": f"Token {self._key}"},
                                      max_size=None, ping_interval=20, close_timeout=CLOSE_TIMEOUT_S) as ws:
            log_event("stt_connect", stream=self.name, attempt=attempt, rate=fmt.sample_rate,
                      params={k: v for k, v in self._params.items()}, keyterms=len(self._keyterms))
            if attempt > 1:
                self._drop_backlog(audio, fmt)
            sender = asyncio.create_task(self._send(ws, audio))
            assembler = TurnAssembler()
            stopped = False
            try:
                async for raw in ws:
                    if isinstance(raw, bytes):
                        continue
                    msg = json.loads(raw)
                    if msg.get("type") == "Error":
                        # quota/auth failures surface mid-stream as Error messages, not as a close
                        # status: carry the code so run() can treat fatal ones as fatal
                        log_event("stt_error", stream=self.name, code=msg.get("code"),
                                  description=str(msg.get("description") or "")[:300])
                        raise StreamError(msg.get("code"), str(msg.get("description") or ""))
                    for kind, text in assembler.handle(msg):
                        self._emit(self.on_final if kind == "final" else self.on_partial, text)
                if sender.done() and sender.exception():
                    raise sender.exception()
            except asyncio.CancelledError:
                stopped = True  # listening turned off: don't fire a question on the way out
                raise
            finally:
                sender.cancel()
                if not stopped:
                    if assembler.shown:
                        self._emit(self.on_partial, "")  # don't leave "hearing:" up through the outage
                    for _, text in assembler.flush_partial():  # a drop mid-question: keep what was heard
                        self._emit(self.on_final, text)
                try:
                    await asyncio.wait_for(ws.send(json.dumps({"type": "CloseStream"})), CLOSE_TIMEOUT_S)
                except Exception:
                    pass

    def _emit(self, callback: Callable[[str], None] | None, text: str) -> None:
        """A bug in a consumer must not look like a network drop (that reconnects and loses the turn)."""
        if not callback:
            return
        try:
            callback(text)
        except Exception as exc:
            log_event("stt_callback_error", stream=self.name, error=f"{type(exc).__name__}: {exc}"[:300],
                      trace=traceback.format_exc()[-1500:])

    def _drop_backlog(self, audio: asyncio.Queue[bytes], fmt: AudioFormat) -> None:
        """Audio queued while the stream was down would arrive as a late burst: keep only a short tail."""
        chunks = []
        while not audio.empty():
            chunks.append(audio.get_nowait())
        keep, size = [], 0
        for chunk in reversed(chunks):
            if size >= fmt.sample_rate * 2 * BACKLOG_KEEP_S:
                break
            keep.append(chunk)
            size += len(chunk)
        for chunk in reversed(keep):
            audio.put_nowait(chunk)
        if len(keep) < len(chunks):
            dropped = sum(len(c) for c in chunks) - size
            log_event("stt_backlog_dropped", stream=self.name, chunks=len(chunks) - len(keep),
                      seconds=round(dropped / (fmt.sample_rate * 2), 1))

    async def _send(self, ws, audio: asyncio.Queue[bytes]) -> None:
        while True:
            try:
                chunk = await asyncio.wait_for(audio.get(), timeout=KEEPALIVE_AFTER)
                await ws.send(chunk)
            except asyncio.TimeoutError:
                await ws.send(json.dumps({"type": "KeepAlive"}))
