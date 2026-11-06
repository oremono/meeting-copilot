import asyncio
import json

import numpy as np
import pytest

from copilot.audio.capture import AudioFormat, downmix
from copilot.gate import QuestionGate
from copilot.stt import deepgram
from copilot.stt.deepgram import DeepgramSTT, TurnAssembler


def results(text: str, is_final: bool, speech_final: bool = False) -> dict:
    return {"type": "Results", "is_final": is_final, "speech_final": speech_final,
            "channel": {"alternatives": [{"transcript": text}]}}


def test_turn_assembles_finals_until_speech_final():
    a = TurnAssembler()
    assert a.handle(results("How would", False)) == [("partial", "How would")]
    assert a.handle(results("How would you design", True)) == [("partial", "How would you design")]
    assert a.handle(results("a rate", False)) == [("partial", "How would you design a rate")]
    assert a.handle(results("a rate limiter?", True, speech_final=True)) == [
        ("final", "How would you design a rate limiter?")]
    assert a.handle(results("", True, speech_final=True)) == []  # nothing pending


def test_utterance_end_flushes_when_speech_final_never_came():
    a = TurnAssembler()
    a.handle(results("Tell me about yourself.", True))
    assert a.handle({"type": "UtteranceEnd"}) == [("final", "Tell me about yourself.")]
    assert a.handle({"type": "UtteranceEnd"}) == []


def test_other_messages_are_ignored():
    a = TurnAssembler()
    assert a.handle({"type": "SpeechStarted"}) == []
    assert a.handle({"type": "Metadata"}) == []


def test_gate_holds_fillers_and_prefixes_them():
    now = [100.0]
    g = QuestionGate(clock=lambda: now[0])
    assert g.push("Okay.") is None
    now[0] += 1
    assert g.push("Tell me about a time you failed.") == "Okay. Tell me about a time you failed."
    assert g.push("Why?") == "Why?"           # a question mark always passes
    assert g.push("Mm-hmm.") is None
    now[0] += 5                               # held fragment expires
    assert g.push("Walk me through your resume.") == "Walk me through your resume."


def test_downmix_averages_channels():
    stereo = np.array([[100, 300], [-200, -400]], dtype=np.int16).tobytes()
    assert np.frombuffer(downmix(stereo, 2), dtype=np.int16).tolist() == [200, -300]


def test_url_carries_format_and_keyterms():
    url = DeepgramSTT("k", keyterms=["Kubernetes", "STAR method"]).url(AudioFormat(48000))
    assert "sample_rate=48000" in url and "model=nova-3" in url and "encoding=linear16" in url
    assert "keyterm=Kubernetes" in url and "keyterm=STAR+method" in url
    assert "token" not in url.lower()  # the key travels in a header, never the URL


def test_empty_final_after_an_interim_clears_the_hearing_line():
    a = TurnAssembler()
    assert a.handle(results("cough", False)) == [("partial", "cough")]
    assert a.handle(results("", True)) == [("partial", "")]          # the interim never became words
    assert a.handle(results("", True)) == []                         # cleared once, not on every empty final
    a.handle(results("um", False))
    assert a.handle(results("", True, speech_final=True)) == [("partial", "")]
    a.handle(results("so", False))
    assert a.handle({"type": "UtteranceEnd"}) == [("partial", "")]


def test_empty_final_keeps_the_finalised_words_on_the_hearing_line():
    a = TurnAssembler()
    a.handle(results("Tell me", True))
    assert a.handle(results("about uh", False)) == [("partial", "Tell me about uh")]
    assert a.handle(results("", True)) == [("partial", "Tell me")]


def test_a_drop_keeps_interim_words_too():
    a = TurnAssembler()
    a.handle(results("How would you", True))
    a.handle(results("design a cache", False))
    assert a.flush_partial() == [("final", "How would you design a cache")]
    assert a.flush_partial() == []


# --- DeepgramSTT against a fake websocket -------------------------------------------------------

class FakeWS:
    def __init__(self, messages, send_hangs=False):
        self.messages, self.sent, self.send_hangs = list(messages), [], send_hangs

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    def __aiter__(self):
        return self

    async def __anext__(self):
        await asyncio.sleep(0)
        if not self.messages:
            raise StopAsyncIteration
        msg = self.messages.pop(0)
        if msg == "hang":
            await asyncio.Event().wait()
        return json.dumps(msg)

    async def send(self, data):
        if self.send_hangs and "CloseStream" in str(data):
            await asyncio.Event().wait()
        self.sent.append(data)


def test_a_failing_callback_is_not_a_network_drop(monkeypatch):
    ws = FakeWS([results("Why", True, speech_final=True), results("next", False)])
    monkeypatch.setattr(deepgram.websockets, "connect", lambda *a, **k: ws)
    stt = DeepgramSTT("k")
    partials = []

    def boom(text):
        raise ValueError("ui bug")

    stt.on_final, stt.on_partial = boom, partials.append
    asyncio.run(stt._session(asyncio.Queue(), AudioFormat(16000)))  # returns normally: no raise
    assert partials == ["next", ""]  # kept reading after the bad callback


def test_refused_key_stops_retrying_with_one_error(monkeypatch):
    from websockets.datastructures import Headers
    from websockets.exceptions import InvalidStatus
    from websockets.http11 import Response

    calls = []

    def refuse(*a, **k):
        calls.append(1)
        raise InvalidStatus(Response(401, "Unauthorized", Headers()))

    monkeypatch.setattr(deepgram.websockets, "connect", refuse)
    stt = DeepgramSTT("k", name="speaker")
    errors = []
    stt.on_error = errors.append
    asyncio.run(asyncio.wait_for(stt.run(asyncio.Queue(), AudioFormat(16000)), 2))
    assert len(calls) == 1 and len(errors) == 1 and "401" in errors[0]


def test_stop_does_not_hang_on_a_dead_socket(monkeypatch):
    ws = FakeWS(["hang"], send_hangs=True)
    seen = {}

    def connect(*a, **k):
        seen.update(k)
        return ws

    monkeypatch.setattr(deepgram.websockets, "connect", connect)
    monkeypatch.setattr(deepgram, "CLOSE_TIMEOUT_S", 0.1)

    async def go():
        task = asyncio.create_task(DeepgramSTT("k")._session(asyncio.Queue(), AudioFormat(16000)))
        await asyncio.sleep(0.05)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(task, 1)

    asyncio.run(go())
    assert seen["close_timeout"] == 0.1


def test_reconnect_drops_the_backlog_to_a_short_tail(monkeypatch):
    ws = FakeWS([])
    monkeypatch.setattr(deepgram.websockets, "connect", lambda *a, **k: ws)
    rate, chunk = 16000, b"\x00\x00" * 800  # 50 ms chunks

    async def go(attempt):
        q = asyncio.Queue()
        for i in range(200):  # 10 s queued while the stream was down
            q.put_nowait(bytes([i % 256]) + chunk[1:])
        stt = DeepgramSTT("k")
        stt._send = lambda ws, audio: asyncio.sleep(0)  # leave the queue alone
        await stt._session(q, AudioFormat(rate), attempt)
        return [q.get_nowait()[0] for _ in range(q.qsize())]

    assert len(asyncio.run(go(1))) == 200          # first connect: nothing dropped
    tail = asyncio.run(go(2))
    assert len(tail) == 20 and tail[-1] == 199 % 256  # 1 s, newest kept, in order
