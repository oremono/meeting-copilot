"""Listening pipeline: two Deepgram streams, one per speaker.

- speaker: loopback capture (what the call app plays) -> on_question
- user:   microphone (headphones assumed, so no echo) -> on_user

With `prefilter=True` (no Jev gate) short speaker fragments go through the
local QuestionGate; with the gate on, every final goes straight through.
Also estimates end of speech (the last loud loopback chunk) for latency logs.
"""

import asyncio
import os
import time
import traceback
from collections.abc import Callable

import numpy as np

from .audio.capture import LoopbackCapture, MicCapture
from .gate import QuestionGate
from .session_log import WavRecorder, log_event
from .stt.deepgram import DeepgramSTT

LOUD_RMS = 400  # int16 RMS above this counts as speech for the end-of-speech estimate
SILENCE_FILL_S = 0.1  # a quiet loopback gets this much silence per empty wait, so speech-to-text can end the turn
WATCH_EVERY_S = 2.0  # how often each capture is checked for a stall (capture.STALL_S) or a stopped stream
STOP_TIMEOUT_S = 5.0  # stop() waits this long for the streams to close, then moves on


class ListenController:
    def __init__(self, on_question: Callable[[str, float], None],
                 on_partial: Callable[[str], None] | None = None,
                 on_error: Callable[[str], None] | None = None,
                 device: str | None = None, keyterms: list[str] = (), *,
                 on_user: Callable[[str], None] | None = None, mic_device: str | None = None,
                 prefilter: bool = True, language: str = "en",
                 record: Callable[[str, int, int | None], "WavRecorder | None"] | None = None) -> None:
        self.on_question = on_question  # (text, seconds from end of speech to final)
        self.on_partial = on_partial
        self.on_error = on_error
        self.on_user = on_user  # None = don't capture the mic
        self._device = device
        self._mic_device = mic_device
        self._keyterms = list(keyterms)
        self._language = language
        self._record = record  # (file name, source rate, output rate or None for 16 kHz) -> recorder or None
        self._recorders: list[WavRecorder] = []
        self._captures: list[LoopbackCapture] = []
        self._tasks: list[asyncio.Task] = []
        self.ended: list[str] = []  # pipeline parts that ended on their own while listening (refused key, crash)
        self._gate = QuestionGate() if prefilter else None
        self._last_loud = 0.0
        self._heard = 0
        self.last_uid = ""  # trace id of the speaker final being handed to on_question ("u7")
        self.device_label = ""
        self.mic_label = ""

    @property
    def active(self) -> bool:
        return any(not t.done() for t in self._tasks)

    @property
    def speaker_off(self) -> bool:
        """Speaker speech-to-text has stopped on its own while listening is still on."""
        return any(what in ("speaker speech-to-text", "speaker audio pump") for what in self.ended)

    async def start(self) -> None:
        if self.active:
            return
        key = os.environ.get("DEEPGRAM_API_KEY", "")
        if not key:
            raise RuntimeError("DEEPGRAM_API_KEY missing; run scripts\\set-deepgram-key.ps1")
        try:
            self._start(key)
        except BaseException:
            await self.stop()  # a half-started pipeline would leave a live capture nobody stops
            raise

    def _start(self, key: str) -> None:
        loop = LoopbackCapture(self._device)
        fmt = loop.start()
        self._captures.append(loop)
        self.device_label = loop.device_label
        stt = self._stt(key, self._final, "speaker")
        stt.on_partial = self.on_partial
        self._spawn(stt.run(self._tap(loop.queue, "speaker", fmt.sample_rate), fmt),
                    "speaker speech-to-text")
        self._spawn(self._watch(loop, "speaker"), "speaker audio watch")
        self.mic_label = ""
        if self.on_user:
            try:
                mic = MicCapture(self._mic_device)
                mic_fmt = mic.start()
            except Exception as exc:  # keep hearing the speaker; say the mic is off
                log_event("mic_failed", error=f"{type(exc).__name__}: {exc}"[:300])
                if self.on_error:
                    self.on_error(f"mic unavailable ({exc}); listening to the speaker only")
            else:
                self._captures.append(mic)
                self.mic_label = mic.device_label
                self._spawn(self._stt(key, self.on_user, "user").run(
                    self._tap(mic.queue, "user", mic_fmt.sample_rate), mic_fmt), "user speech-to-text")
                self._spawn(self._watch(mic, "user"), "user audio watch")
        log_event("listen_start", speaker_device=self.device_label, speaker_rate=fmt.sample_rate,
                  mic_device=self.mic_label or None, language=self._language, keyterms=len(self._keyterms),
                  recording=bool(self._recorders))

    async def stop(self) -> None:
        for task in self._tasks:
            task.cancel()
        if self._tasks:  # bounded: a half-dead socket must not keep listening from restarting
            _, pending = await asyncio.wait(self._tasks, timeout=STOP_TIMEOUT_S)
            if pending:
                log_event("listen_stop_slow", pending=len(pending))
        self._tasks.clear()
        self.ended.clear()  # after the wait: a task dying as it is cancelled is not news
        for capture in self._captures:
            try:
                capture.stop()
            except Exception as exc:
                log_event("capture_stop_failed", error=f"{type(exc).__name__}: {exc}"[:300])
        self._captures.clear()
        for rec in self._recorders:
            try:
                rec.close()
            except Exception as exc:  # a full disk must not abort stop(): the rest still closes
                log_event("recorder_close_failed", error=f"{type(exc).__name__}: {exc}"[:300])
        self._recorders.clear()
        self._last_loud = 0.0  # the first final after the next start must not inherit a stale clock
        log_event("listen_stop")

    def _stt(self, key: str, on_final: Callable[[str], None], name: str) -> DeepgramSTT:
        stt = DeepgramSTT(key, keyterms=self._keyterms, language=self._language, name=name)
        stt.on_final = on_final
        stt.on_error = self.on_error
        return stt

    def _tap(self, source: asyncio.Queue[bytes], name: str, rate: int) -> asyncio.Queue[bytes]:
        """Pass audio through, recording it to the session and noting when the speaker was last loud."""
        out: asyncio.Queue[bytes] = asyncio.Queue(maxsize=400)
        # two copies while listening: 16 kHz (what STT replays use) and the original rate as captured
        recs: list[WavRecorder] = []
        if self._record:
            for rec in (self._record(name, rate, None), self._record(f"{name}-original", rate, rate)):
                if rec:
                    recs.append(rec)
                    self._recorders.append(rec)  # immediately: a later _record() failure must not
                    log_event("recording", stream=name, file=rec.path.name, source_rate=rate)  # leak it

        # loopback sends nothing once the call goes quiet, so Deepgram's clock stops and the last line never
        # ends (rehearsal: a final 15 s late, another never). Feed it real-time silence while nothing plays.
        fill = name == "speaker"
        fill_bytes = b"\x00\x00" * int(rate * SILENCE_FILL_S)

        async def pump() -> None:
            while True:
                if fill:
                    try:
                        chunk = await asyncio.wait_for(source.get(), SILENCE_FILL_S)
                    except asyncio.TimeoutError:
                        chunk = fill_bytes
                else:
                    chunk = await source.get()
                for rec in list(recs):
                    try:
                        rec.write(chunk)
                    except Exception as exc:  # a full disk stops the recording, never the listening
                        recs.remove(rec)
                        if rec in self._recorders:
                            self._recorders.remove(rec)
                        log_event("recording_failed", stream=name, file=rec.path.name,
                                  error=f"{type(exc).__name__}: {exc}"[:300])
                        if self.on_error:
                            self.on_error(f"recording {rec.path.name} stopped ({exc}); still listening"[:200])
                if name == "speaker":
                    samples = np.frombuffer(chunk, dtype=np.int16).astype(np.float32)
                    if samples.size and np.sqrt(np.mean(samples ** 2)) > LOUD_RMS:
                        self._last_loud = time.monotonic()
                if out.full():
                    out.get_nowait()
                out.put_nowait(chunk)

        self._spawn(pump(), f"{name} audio pump")
        return out

    def _spawn(self, coro, what: str) -> asyncio.Task:
        task = asyncio.create_task(coro)
        task.add_done_callback(lambda t: self._task_done(t, what))
        self._tasks.append(task)
        return task

    def _task_done(self, task: asyncio.Task, what: str) -> None:
        """A pipeline task ending while listening is on means that part went quiet: log it and say so."""
        if task.cancelled():
            return
        self.ended.append(what)  # the status line reads this: listening must not claim a stopped part
        exc = task.exception()
        if exc is None:  # speech-to-text gave up on a refused key; it already said why
            log_event("listen_task_end", task=what)
            return
        log_event("listen_task_died", task=what, error=f"{type(exc).__name__}: {exc}"[:300],
                  trace="".join(traceback.format_exception(exc))[-1500:])
        if self.on_error:
            self.on_error(f"{what} crashed ({type(exc).__name__}: {exc}); restart listening"[:200])

    async def _watch(self, capture: LoopbackCapture, name: str) -> None:
        """Warn (once per stall, never stopping) when a capture stops delivering audio."""
        warned = False
        while True:
            await asyncio.sleep(WATCH_EVERY_S)
            idle = time.monotonic() - capture.last_chunk_at
            running = capture.running()
            if running and idle <= capture.STALL_S:
                if warned:
                    warned = False
                    log_event("audio_resumed", stream=name)
                continue
            if warned:
                continue
            warned = True
            log_event("audio_stall", stream=name, device=capture.device_label, idle_s=round(idle, 1),
                      stream_running=running)
            if not self.on_error:
                continue
            if not running:
                self.on_error(f"{name} audio stopped ({capture.device_label}); restart listening")
            elif name == "speaker":
                self.on_error(f"no audio from {capture.device_label} for {idle:.0f} s; if the speaker "
                              "is talking, the call plays to another output device")
            else:
                self.on_error(f"microphone {capture.device_label} sent nothing for {idle:.0f} s; "
                              "is it disconnected?")

    def _final(self, text: str) -> None:
        delay = time.monotonic() - self._last_loud if self._last_loud else 0.0
        self._heard += 1
        self.last_uid = f"u{self._heard}"  # carried into the decision, which names the card it made
        log_event("heard", speaker="speaker", text=text, uid=self.last_uid,
                  end_of_speech_to_final_s=round(delay, 2))  # speech ended at t - this
        question = self._gate.push(text) if self._gate else text
        if question:
            self.on_question(question, delay)
