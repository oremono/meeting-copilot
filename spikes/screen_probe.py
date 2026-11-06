"""Check screen context on a real coding page (CoderPad, LeetCode, HackerRank...).

Run it, then switch to the coding window before the countdown ends. It grabs
the focused window like the app does, OCRs it, and asks Jev about a question
on the on-screen code. Results go to logs\\screen-probe.txt and .png.

Run: .venv\\Scripts\\python -u spikes\\screen_probe.py [--delay 8] [--question "..."]
"""

import argparse
import asyncio
import ctypes
import os
import sys
import time
from pathlib import Path

from dotenv import load_dotenv
from PIL import Image

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from copilot.jev_gate import JevGate, decide  # noqa: E402
from copilot.screen_context import MAX_TEXT, ScreenSnapshot, ScreenWatcher, crop_browser_chrome, ocr  # noqa: E402

ROOT = Path(__file__).resolve().parent.parent
LOGS = ROOT / "logs"


async def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--delay", type=int, default=8)
    ap.add_argument("--question", default="Why did you write it this way? Is there anything you'd change?")
    ap.add_argument("--image", help="OCR a saved raw window capture instead of grabbing (with --app/--title/--dpi)")
    ap.add_argument("--app", default="chrome.exe")
    ap.add_argument("--title", default="")
    ap.add_argument("--dpi", type=int, default=120)
    args = ap.parse_args()
    load_dotenv(ROOT / ".env")
    ctypes.windll.shcore.SetProcessDpiAwareness(2)  # physical pixels, as under Qt
    LOGS.mkdir(exist_ok=True)

    watcher = ScreenWatcher(ignore_pid=-1)
    t0 = time.perf_counter()
    if args.image:
        img = crop_browser_chrome(Image.open(args.image).convert("RGB"), args.app, args.dpi)
        snap = ScreenSnapshot(args.app, args.title, (await ocr(img))[:MAX_TEXT], img, time.monotonic())
        watcher.last_ocr_seconds = time.perf_counter() - t0
    else:
        for left in range(args.delay, 0, -1):
            print(f"switch to the coding window... {left}", flush=True)
            await asyncio.sleep(1)
        snap = await watcher.refresh()
        if snap.image is not None:
            snap.image.save(LOGS / "screen-probe.png")
    grab_total = time.perf_counter() - t0

    lines = [f"app: {snap.app}", f"title: {snap.title}",
             f"grab + OCR: {grab_total:.2f}s (OCR {watcher.last_ocr_seconds:.2f}s), {len(snap.text)} chars",
             "", "---- OCR text ----", snap.text, "------------------", ""]

    key = os.environ.get("TYPESAFE_API_KEY", "")
    if key:
        gate = JevGate(key, timeout=5.0)
        await gate.warm()
        state = {"transcript": {"latest": args.question, "seconds_since_previous": 40.0,
                                "recent": [{"t": -90.0, "speaker": "speaker",
                                            "text": "Okay, let's move on to the coding problem on your screen."},
                                           {"t": -60.0, "speaker": "user",
                                            "text": "Sure, let me start writing a solution."}]},
                 "cards": [], "inflight": None, "screen": snap.packet(), "meeting": {"round": "coding"}}
        v = await gate.evaluate(state)
        await gate.close()
        if v:
            action, _ = decide(v, None)
            lines += [f"question: {args.question}",
                      f"jev {v.seconds:.2f}s: type={v.type}({v.type_p:.2f}) question_mass={v.question_mass:.2f} "
                      f"needs_screen={v.needs_screen:.2f} mode={v.mode} kind={v.kind} -> action={action}"]
        else:
            lines.append("jev call failed")
    report = "\n".join(lines)
    (LOGS / "screen-probe.txt").write_text(report, encoding="utf-8")
    print(report)
    print(f"\nsaved {LOGS / 'screen-probe.txt'} and screen-probe.png")


if __name__ == "__main__":
    asyncio.run(main())
