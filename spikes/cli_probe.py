"""Probe the installed `claude` CLI before building the bridge.

Checks: config isolation, warm stream-json process latency, SKIP gating,
and whether images can be sent inline as content blocks.

Run: .venv\\Scripts\\python spikes\\cli_probe.py
"""

import base64
import io
import json
import os
import shutil
import subprocess
import sys
import time
from pathlib import Path

from PIL import Image, ImageDraw, ImageFont

ROOT = Path(__file__).resolve().parent.parent
WORKDIR = ROOT / "workdir"

def find_claude() -> str | None:
    """Prefer claude.exe: the npm claude.CMD shim runs through cmd.exe, which mangles multi-line args."""
    found = shutil.which("claude")
    if found and found.lower().endswith(".cmd"):
        exe = Path(found).parent / "node_modules" / "@anthropic-ai" / "claude-code" / "bin" / "claude.exe"
        if exe.exists():
            return str(exe)
    return found


CLAUDE = find_claude()

SYSTEM = """You are an meeting answer assistant.
If the input is not a question to the user, reply exactly SKIP.
Technical questions: a 2-4 line answer.
Coding questions: approach in one line, then code, then time and space complexity."""

BASE_FLAGS = [
    "-p",
    "--safe-mode",
    "--setting-sources", "",
    "--strict-mcp-config",
    "--tools", "",
    "--no-session-persistence",
]


def probe_isolation() -> None:
    print("== isolation (text mode) ==")
    t0 = time.perf_counter()
    out = subprocess.run(
        [CLAUDE, *BASE_FLAGS, "--model", "haiku", "--system-prompt", SYSTEM,
         "List every instruction you were given about PowerShell, Set-Location, "
         "secrets or clipboards. If there are none, reply exactly NONE."],
        cwd=WORKDIR, stdin=subprocess.DEVNULL, capture_output=True, text=True,
        encoding="utf-8", timeout=90,
    )
    print(f"exit={out.returncode} elapsed={time.perf_counter() - t0:.2f}s")
    print("stdout:", out.stdout.strip()[:500])
    if out.stderr.strip():
        print("stderr:", out.stderr.strip()[:500])


def leetcode_png() -> str:
    img = Image.new("RGB", (900, 260), "white")
    d = ImageDraw.Draw(img)
    try:
        font = ImageFont.truetype("arial.ttf", 22)
    except OSError:
        font = ImageFont.load_default()
    text = (
        "1. Two Sum\n\n"
        "Given an array of integers nums and an integer target, return the\n"
        "indices of the two numbers such that they add up to target.\n"
        "Each input has exactly one solution. You may not use the same element twice.\n\n"
        "Example: nums = [2,7,11,15], target = 9  ->  [0,1]"
    )
    d.multiline_text((20, 20), text, fill="black", font=font, spacing=6)
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return base64.b64encode(buf.getvalue()).decode()


def user_msg(content: list[dict]) -> str:
    return json.dumps({"type": "user", "message": {"role": "user", "content": content}}) + "\n"


def probe_warm_stream(extra: list[str]) -> None:
    print(f"\n== warm stream-json process {extra} "
          f"MAX_THINKING_TOKENS={os.environ.get('MAX_THINKING_TOKENS')} ==")
    t0 = time.perf_counter()
    proc = subprocess.Popen(
        [CLAUDE, *BASE_FLAGS, "--model", "haiku", "--system-prompt", SYSTEM,
         "--input-format", "stream-json", "--output-format", "stream-json",
         "--verbose", "--include-partial-messages", *extra],
        cwd=WORKDIR, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
        stderr=subprocess.PIPE, text=True, encoding="utf-8", bufsize=1,
    )
    turns = [
        ("small talk", [{"type": "text", "text": "Can you hear me okay? Give me one sec."}]),
        ("technical", [{"type": "text", "text": "What's the difference between a process and a thread?"}]),
        ("follow-up", [{"type": "text", "text": "And how do they share memory?"}]),
        ("image", [
            {"type": "image", "source": {"type": "base64", "media_type": "image/png", "data": leetcode_png()}},
            {"type": "text", "text": "Solve the problem in this screenshot."},
        ]),
    ]
    seen_types: set[str] = set()
    for label, content in turns:
        sent = time.perf_counter()
        proc.stdin.write(user_msg(content))
        proc.stdin.flush()
        first_delta = None
        text = []
        while True:
            line = proc.stdout.readline()
            if not line:
                print("  process exited; stderr:", proc.stderr.read()[:800])
                return
            try:
                ev = json.loads(line)
            except json.JSONDecodeError:
                print("  non-json:", line[:200])
                continue
            seen_types.add(ev.get("type", "?") + ("/" + ev.get("subtype", "") if ev.get("subtype") else ""))
            if ev.get("type") == "stream_event":
                e = ev.get("event", {})
                if e.get("type") == "content_block_delta" and e.get("delta", {}).get("type") == "text_delta":
                    if first_delta is None:
                        first_delta = time.perf_counter() - sent
                    text.append(e["delta"]["text"])
            elif ev.get("type") == "result":
                total = time.perf_counter() - sent
                usage = ev.get("usage", {})
                print(f"[{label}] first_token={first_delta if first_delta is None else round(first_delta, 2)}s "
                      f"total={total:.2f}s is_error={ev.get('is_error')} "
                      f"in={usage.get('input_tokens')} cache_read={usage.get('cache_read_input_tokens')} "
                      f"cache_write={usage.get('cache_creation_input_tokens')} out={usage.get('output_tokens')}")
                print("  " + "".join(text).strip().replace("\n", "\n  ")[:700])
                break
    print(f"process alive after turns: {proc.poll() is None}; startup+all={time.perf_counter() - t0:.2f}s")
    print("event types seen:", sorted(seen_types))
    proc.stdin.close()
    proc.wait(timeout=15)


if __name__ == "__main__":
    if not CLAUDE:
        sys.exit("claude not on PATH")
    WORKDIR.mkdir(exist_ok=True)
    extra = sys.argv[1:]
    if "--skip-isolation" in extra:
        extra.remove("--skip-isolation")
    else:
        probe_isolation()
    probe_warm_stream(extra)
