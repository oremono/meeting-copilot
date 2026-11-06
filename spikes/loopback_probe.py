"""Capture loopback while Windows SAPI speaks a sentence; report levels and save a WAV.

Run: .venv\\Scripts\\python -u spikes\\loopback_probe.py [out.wav]
"""

import asyncio
import subprocess
import sys
import time
import wave
from pathlib import Path

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from copilot.audio.capture import LoopbackCapture  # noqa: E402

SPEAK = Path(__file__).resolve().parent / "speak.ps1"


async def main() -> None:
    out = Path(sys.argv[1]) if len(sys.argv) > 1 else None
    cap = LoopbackCapture()
    fmt = cap.start()
    print(f"capturing {cap.device_label} at {fmt.sample_rate} Hz mono")
    speaker = await asyncio.create_subprocess_exec(
        "powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", str(SPEAK),
        "How would you design a rate limiter for a public API?")
    chunks: list[bytes] = []
    t0 = time.perf_counter()
    while time.perf_counter() - t0 < 7:
        try:
            chunks.append(await asyncio.wait_for(cap.queue.get(), timeout=0.5))
        except asyncio.TimeoutError:
            pass
    await speaker.wait()
    cap.stop()
    pcm = b"".join(chunks)
    samples = np.frombuffer(pcm, dtype=np.int16).astype(np.float32)
    secs = len(samples) / fmt.sample_rate
    rms = float(np.sqrt(np.mean(samples ** 2))) if len(samples) else 0.0
    print(f"chunks={len(chunks)} audio={secs:.2f}s rms={rms:.0f} peak={int(np.abs(samples).max()) if len(samples) else 0}")
    if out:
        with wave.open(str(out), "wb") as w:
            w.setnchannels(1)
            w.setsampwidth(2)
            w.setframerate(fmt.sample_rate)
            w.writeframes(pcm)
        print(f"saved {out}")


if __name__ == "__main__":
    asyncio.run(main())
