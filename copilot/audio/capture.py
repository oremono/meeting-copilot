"""WASAPI loopback capture: what the call app plays (the speaker) as 16-bit mono PCM.

The PortAudio callback runs on its own thread and hands chunks to the asyncio
loop. A loopback stream delivers nothing while the device plays silence, so
consumers must not treat a quiet queue as a dead stream.
"""

import asyncio
import time
from dataclasses import dataclass

import numpy as np
import pyaudiowpatch as pyaudio


@dataclass(frozen=True)
class AudioFormat:
    sample_rate: int
    channels: int = 1  # always mono after downmix


def downmix(data: bytes, channels: int) -> bytes:
    """Interleaved int16 frames -> mono int16 by averaging channels."""
    if channels == 1:
        return data
    frames = np.frombuffer(data, dtype=np.int16).reshape(-1, channels)
    return frames.mean(axis=1).astype(np.int16).tobytes()


def list_loopback_devices() -> list[str]:
    p = pyaudio.PyAudio()
    try:
        return [d["name"] for d in p.get_loopback_device_info_generator()]
    finally:
        p.terminate()


class LoopbackCapture:
    # No chunk for this long counts as a stall worth a warning. Loopback is silent while nothing plays,
    # so a quiet call looks exactly like a lost device: only a long gap is reported, and only as a hint.
    STALL_S = 60.0

    def __init__(self, device_name: str | None = None, chunk_ms: int = 50) -> None:
        self.device_name = device_name  # substring of the loopback device; None = default output
        self.chunk_ms = chunk_ms
        self.queue: asyncio.Queue[bytes] = asyncio.Queue(maxsize=400)  # ~20 s of 50 ms chunks
        self.format: AudioFormat | None = None
        self.device_label = ""
        self._pa: pyaudio.PyAudio | None = None
        self._stream = None
        self._loop: asyncio.AbstractEventLoop | None = None
        self._channels = 1
        self.last_chunk_at = 0.0  # monotonic time of the last PortAudio callback

    def _find_device(self) -> dict:
        if not self.device_name:
            return self._pa.get_default_wasapi_loopback()
        for dev in self._pa.get_loopback_device_info_generator():
            if self.device_name.lower() in dev["name"].lower():
                return dev
        raise LookupError(f"no loopback device matching {self.device_name!r}; have: {list_loopback_devices()}")

    def start(self) -> AudioFormat:
        self._loop = asyncio.get_running_loop()
        self._pa = pyaudio.PyAudio()
        try:
            dev = self._find_device()
            rate = int(dev["defaultSampleRate"])
            self._channels = int(dev["maxInputChannels"])
            self.last_chunk_at = time.monotonic()
            self._stream = self._pa.open(
                format=pyaudio.paInt16, channels=self._channels, rate=rate, input=True,
                input_device_index=dev["index"], frames_per_buffer=rate * self.chunk_ms // 1000,
                stream_callback=self._callback,
            )
        except BaseException:
            self.stop()  # don't leak the PyAudio instance when the device can't be found or opened
            raise
        self.device_label = dev["name"]
        self.format = AudioFormat(rate)
        return self.format

    def running(self) -> bool:
        """False once PortAudio has stopped the stream (an error in the callback, a device it gave up on)."""
        try:
            return self._stream is not None and bool(self._stream.is_active())
        except Exception:
            return False

    def _callback(self, in_data, frame_count, time_info, status):
        self.last_chunk_at = time.monotonic()
        mono = downmix(in_data, self._channels)
        self._loop.call_soon_threadsafe(self._put, mono)
        return None, pyaudio.paContinue

    def _put(self, chunk: bytes) -> None:
        if self.queue.full():  # consumer stalled: drop the oldest audio rather than block PortAudio
            self.queue.get_nowait()
        self.queue.put_nowait(chunk)

    def stop(self) -> None:
        if self._stream:
            self._stream.stop_stream()
            self._stream.close()
            self._stream = None
        if self._pa:
            self._pa.terminate()
            self._pa = None


class MicCapture(LoopbackCapture):
    """The user's microphone (WASAPI input). Headphones are assumed, so there's no echo handling."""

    STALL_S = 10.0  # a mic delivers every 50 ms, silence included, so a short gap means it's gone

    def _find_device(self) -> dict:
        wasapi = self._pa.get_host_api_info_by_type(pyaudio.paWASAPI)
        if not self.device_name:
            return self._pa.get_device_info_by_index(wasapi["defaultInputDevice"])
        for i in range(self._pa.get_device_count()):
            dev = self._pa.get_device_info_by_index(i)
            if (dev["hostApi"] == wasapi["index"] and dev["maxInputChannels"] > 0
                    and not dev.get("isLoopbackDevice") and self.device_name.lower() in dev["name"].lower()):
                return dev
        raise LookupError(f"no WASAPI microphone matching {self.device_name!r}")
