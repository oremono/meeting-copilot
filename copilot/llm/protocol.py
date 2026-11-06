"""stream-json message builders and event parsing for the claude CLI.

Verified against claude 2.1.289 by spikes/cli_probe.py and spikes/overlap_probe.py.
"""

import base64
import itertools
import json
import os
from dataclasses import dataclass


@dataclass(frozen=True)
class TextDelta:
    text: str


@dataclass(frozen=True)
class MessageStop:
    """The answer is complete. The turn's `result` follows ~1.4 s later."""


@dataclass(frozen=True)
class TurnResult:
    ok: bool
    reason: str  # terminal_reason when present (completed, aborted_streaming), else subtype
    error: str = ""
    cost_usd: float = 0.0
    duration_ms: int = 0
    usage: dict | None = None  # token counts, for the session log


@dataclass(frozen=True)
class WorkerError:
    message: str


Event = TextDelta | MessageStop | TurnResult | WorkerError


def user_message(text: str, images: list[bytes] = (), priority: str | None = None) -> bytes:
    """One stream-json user line. priority "now" cuts a streaming answer short."""
    content: list[dict] = [
        {"type": "image",
         "source": {"type": "base64", "media_type": "image/png", "data": base64.b64encode(img).decode()}}
        for img in images
    ]
    content.append({"type": "text", "text": text})
    msg: dict = {"type": "user", "message": {"role": "user", "content": content}}
    if priority:
        msg["priority"] = priority
    return (json.dumps(msg) + "\n").encode("utf-8")


_request_ids = itertools.count(1)


def interrupt_request() -> bytes:
    request_id = f"req_{next(_request_ids)}_{os.urandom(4).hex()}"
    msg = {"type": "control_request", "request_id": request_id, "request": {"subtype": "interrupt"}}
    return (json.dumps(msg) + "\n").encode("utf-8")


def parse_event(line: str) -> Event | None:
    """Map one stdout line to an Event; None for lines the bridge ignores."""
    try:
        ev = json.loads(line)
    except json.JSONDecodeError:
        return None
    if not isinstance(ev, dict):  # valid JSON but not an object; ev.get would raise and kill the reader
        return None
    kind = ev.get("type")
    if kind == "stream_event":
        inner = ev.get("event")
        if not isinstance(inner, dict):
            return None
        delta = inner.get("delta")
        if inner.get("type") == "content_block_delta" and isinstance(delta, dict) \
                and delta.get("type") == "text_delta":
            return TextDelta(str(delta.get("text") or ""))
        if inner.get("type") == "message_stop":
            return MessageStop()
        return None
    if kind == "result":
        ok = not ev.get("is_error")
        reason = ev.get("terminal_reason") or ev.get("subtype", "")
        error = "" if ok else str(ev.get("result") or ev.get("subtype") or "unknown error")
        return TurnResult(ok, reason, error, float(ev.get("total_cost_usd") or 0.0),
                          int(ev.get("duration_ms") or 0), ev.get("usage"))
    return None
