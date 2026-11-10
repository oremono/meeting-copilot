import asyncio
import time
import wave

import pytest

from copilot import listening
from copilot.audio import capture
from copilot.listening import ListenController
from copilot.session_log import RECORD_RATE, WavRecorder
from copilot.transcript import Transcript


def controller(errors):
    return ListenController(lambda text, delay: None, on_error=errors.append)


def test_wav_header_is_valid_within_a_second(tmp_path):
    now = [0.0]
    rec = WavRecorder(tmp_path / "i.wav", RECORD_RATE, clock=lambda: now[0])
    chunk = b"\x01\x00" * (RECORD_RATE // 20)  # 50 ms
    for i in range(1, 22):                       # 1.05 s of audio, then the app is killed (no close)
        now[0] = i * 0.05
        rec.write(chunk)
    with wave.open(str(tmp_path / "i.wav")) as w:
        assert w.getnframes() / w.getframerate() >= 1.0
    rec.close()


def test_a_crashed_task_is_logged_and_reported():
    errors = []

    async def go():
        c = controller(errors)

        async def pump():
            raise OSError("disk gone")

        c._spawn(pump(), "speaker audio pump")
        await asyncio.sleep(0.01)
        c._spawn(asyncio.sleep(0), "user speech-to-text")  # a clean end is not a crash
        await asyncio.sleep(0.01)
        await c.stop()

    asyncio.run(go())
    assert len(errors) == 1 and "speaker audio pump crashed" in errors[0] and "disk gone" in errors[0]


def test_a_failing_recorder_does_not_stop_the_audio():
    errors = []

    class BadRecorder:
        path = type("P", (), {"name": "speaker.wav"})()

        def write(self, chunk):
            raise OSError("No space left on device")

        def close(self):
            pass

    async def go():
        c = ListenController(lambda t, d: None, on_error=errors.append, record=lambda name, rate, out: BadRecorder())
        source = asyncio.Queue()
        out = c._tap(source, "speaker", 16000)
        for _ in range(3):
            source.put_nowait(b"\x00\x00" * 800)
        await asyncio.sleep(0.05)
        got = out.qsize()
        await c.stop()
        return got

    assert asyncio.run(go()) == 3
    assert len(errors) == 2 and all("still listening" in e for e in errors)  # once per recorder copy


class FakeCapture:
    STALL_S = 0.2
    device_label = "Headphones [Loopback]"

    def __init__(self):
        self.last_chunk_at = time.monotonic()
        self.alive = True
        self.stopped = False

    def running(self):
        return self.alive

    def stop(self):
        self.stopped = True


def test_watch_warns_once_per_stall_and_rearms(monkeypatch):
    monkeypatch.setattr(listening, "WATCH_EVERY_S", 0.05)
    errors = []
    cap = FakeCapture()

    async def go():
        c = controller(errors)
        c._spawn(c._watch(cap, "speaker"), "speaker audio watch")
        await asyncio.sleep(0.5)                 # stalled: one warning, not one per check
        assert len(errors) == 1 and "no audio from" in errors[0]
        cap.last_chunk_at = time.monotonic() + 10  # audio is back
        await asyncio.sleep(0.15)
        cap.alive = False                        # then PortAudio stops the stream
        await asyncio.sleep(0.15)
        await c.stop()

    asyncio.run(go())
    assert len(errors) == 2 and "audio stopped" in errors[1]


def test_a_failed_start_stops_the_capture_it_opened(monkeypatch):
    monkeypatch.setenv("DEEPGRAM_API_KEY", "test-not-a-key")
    caps = []

    class StartingCapture(FakeCapture):
        queue = asyncio.Queue()

        def __init__(self, device):
            super().__init__()
            caps.append(self)

        def start(self):
            return capture.AudioFormat(16000)

    def record(name, rate, out):
        raise OSError("can't open the WAV")

    monkeypatch.setattr(listening, "LoopbackCapture", StartingCapture)

    async def go():
        c = ListenController(lambda t, d: None, record=record)
        with pytest.raises(OSError):
            await c.start()
        return c

    c = asyncio.run(go())
    assert caps and caps[0].stopped and not c._captures and not c.active


def test_capture_start_failure_releases_portaudio(monkeypatch):
    terminated = []

    class FakePA:
        def get_default_wasapi_loopback(self):
            raise OSError("no output device")

        def terminate(self):
            terminated.append(1)

    monkeypatch.setattr(capture.pyaudio, "PyAudio", FakePA)

    async def go():
        with pytest.raises(OSError):
            capture.LoopbackCapture().start()

    asyncio.run(go())
    assert terminated == [1]


def test_transcript_keeps_spoken_order_when_a_turn_is_added_late():
    now = [100.0]
    t = Transcript(clock=lambda: now[0])
    arrived = now[0]                 # speaker final arrives, waits for the director's lock
    now[0] = 102.0
    t.add("user", "So I'd use a heap")
    now[0] = 104.0
    t.add("speaker", "What's the time complexity?", at=arrived)
    assert [r["speaker"] for r in t.recent()] == ["speaker", "user"]
    assert t.seconds_since_last("speaker") == 4.0


def test_quiet_loopback_feeds_silence_so_the_turn_can_end():
    import asyncio
    from copilot.listening import SILENCE_FILL_S, ListenController

    async def run():
        lc = ListenController(lambda t, d: None)
        source: asyncio.Queue[bytes] = asyncio.Queue()
        out = lc._tap(source, "speaker", 16_000)
        chunk = await asyncio.wait_for(out.get(), 1.0)       # nothing played: silence comes out anyway
        mic_out = lc._tap(asyncio.Queue(), "user", 16_000)
        await asyncio.sleep(SILENCE_FILL_S * 3)
        for t in lc._tasks:
            t.cancel()
        return chunk, mic_out.qsize()

    chunk, mic_chunks = asyncio.run(run())
    assert chunk == b"\x00\x00" * int(16_000 * SILENCE_FILL_S)
    assert mic_chunks == 0                                     # the mic delivers its own silence


class QueueCapture(FakeCapture):
    def __init__(self, device):
        super().__init__()
        self.queue = asyncio.Queue()

    def start(self):
        return capture.AudioFormat(16000)


def _listening_with_stt(monkeypatch, session):
    """A controller (fake capture, no mic) whose speaker speech-to-text runs `session` per connect attempt."""
    from copilot.stt import deepgram
    monkeypatch.setenv("DEEPGRAM_API_KEY", "test-not-a-key")
    monkeypatch.setattr(listening, "LoopbackCapture", QueueCapture)
    monkeypatch.setattr(deepgram.DeepgramSTT, "_session", session)
    real_sleep = asyncio.sleep
    monkeypatch.setattr(asyncio, "sleep", lambda d, *a: real_sleep(min(d, 0.01), *a))  # no 1 s reconnect backoff
    return ListenController(lambda t, d: None, on_error=lambda e: None)


def test_fatal_stt_end_turns_speaker_off(monkeypatch):     # CASE-02-04: a refused key, status said listening
    from copilot.stt.deepgram import StreamError

    async def session(self, audio, fmt, attempt=1):
        raise StreamError(401, "bad key")

    async def go():
        c = _listening_with_stt(monkeypatch, session)
        await c.start()
        await asyncio.sleep(0.05)
        state = (c.speaker_off, list(c.ended))
        await c.stop()
        return state, c.speaker_off, c.ended

    (off, ended), off_after_stop, ended_after_stop = asyncio.run(go())
    assert off and ended == ["speaker speech-to-text"]
    assert not off_after_stop and ended_after_stop == []  # a fresh start begins clean


def test_stt_drop_and_reconnect_keeps_speaker_on(monkeypatch):
    attempts = []

    async def session(self, audio, fmt, attempt=1):
        attempts.append(attempt)
        if attempt == 1:
            raise ConnectionError("network blip")
        await asyncio.Event().wait()                          # reconnected: streams until stopped

    async def go():
        c = _listening_with_stt(monkeypatch, session)
        await c.start()
        for _ in range(50):
            if len(attempts) >= 2:
                break
            await asyncio.sleep(0.01)
        state = (c.speaker_off, list(c.ended))
        await c.stop()
        return state

    assert asyncio.run(go()) == (False, [])
    assert attempts == [1, 2]
