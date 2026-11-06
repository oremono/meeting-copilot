"""Replay logged card prompts through the official claude CLI, to compare models and prompts.

Usage:
  .venv\\Scripts\\python -u scripts\\replay_cards.py SESSION --models claude-sonnet-5-5 [--mode cold|warm] [--out out.json]

SESSION is a folder under logs\\sessions. --cards defaults to the rows of
docs\\replay-pass-rules.md, which also holds the pass rules for that session.

cold: one fresh process per card, for grading. Each card sees the memo and transcript the live card saw, not the
worker's earlier turns.
warm: one long-lived process per model, prompts in turn, timed from the stdin write to the first text. This is
what a card sees live, minus the app's own queueing.

The system prompt is today's RULES plus an optional --context-file, matching the app. Prompts in the
log hold the memo as it was on that day. Prints one summary row per model; grading is by hand, against the rules.
"""

import argparse
import asyncio
import json
import os
import re
import statistics
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from copilot.llm.prompt import build_system_prompt  # noqa: E402
from copilot.state_keeper import memo_text  # noqa: E402
from spikes.cli_probe import find_claude  # noqa: E402

PASS_RULES = ROOT / "docs" / "replay-pass-rules.md"
READ_TIMEOUT_S = 180
COLD_CONCURRENCY = 3
WARM_PAUSE_S = 3


def default_cards() -> list[int]:
    return [int(m.group(1)) for m in re.finditer(r"^\| (\d+) \|", PASS_RULES.read_text(encoding="utf-8"), re.M)]


def memo_at(memos: list[dict], ts: str) -> dict | None:
    """The memo in force at `ts`: the newest one that landed at or before it. Rows are in time order."""
    return next((m["memo"] for m in reversed(memos) if m["ts"] <= ts), None)


def swap_state(prompt: str, memo: dict | None) -> str:
    """Replace a logged prompt's State block, so a card can be graded against a rebuilt memo."""
    if not memo:
        return prompt
    state = "State:\n" + memo_text(memo) + "\n\n"
    return re.sub(r"\AState:\n.*?\n\n(?=Conversation)", lambda _: state, prompt, count=1, flags=re.S)


def last_prompts(session: Path, cards: list[int], memos: list[dict] | None = None) -> dict[int, str]:
    """The last ask per card, which is what produced the card the user last saw."""
    out = {}
    with (session / "events.jsonl").open(encoding="utf-8") as fh:
        for line in fh:
            e = json.loads(line)
            if e["kind"] == "ask" and e["card"] in cards:
                out[e["card"]] = swap_state(e["prompt"], memo_at(memos, e["ts"])) if memos else e["prompt"]
    missing = [c for c in cards if c not in out]
    if missing:
        raise SystemExit(f"no ask rows for cards {missing}")
    return out


def card_words(text: str) -> int:
    body = re.sub(r"```.*?```", "", text, flags=re.S)
    return len(" ".join(line for line in body.splitlines() if not line.startswith("@@")).split())


async def spawn(claude: str, model: str, system_file: Path, cwd: Path):
    cmd = [claude, "-p", "--model", model, "--safe-mode", "--setting-sources", "", "--strict-mcp-config", "--tools", "",
           "--no-session-persistence", "--input-format", "stream-json", "--output-format", "stream-json",
           "--verbose", "--include-partial-messages", "--system-prompt-file", str(system_file)]
    return await asyncio.create_subprocess_exec(*cmd, cwd=cwd, env={**os.environ, "MAX_THINKING_TOKENS": "0"},
                                                stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
                                                stderr=asyncio.subprocess.DEVNULL, limit=2 ** 24)


async def turn(proc, prompt: str) -> dict:
    msg = {"type": "user", "message": {"role": "user", "content": [{"type": "text", "text": prompt}]}}
    t0 = time.monotonic()
    proc.stdin.write((json.dumps(msg) + "\n").encode("utf-8"))
    await proc.stdin.drain()
    first = stop = model = cost = None
    text = ""
    while True:
        line = await asyncio.wait_for(proc.stdout.readline(), timeout=READ_TIMEOUT_S)
        if not line:
            break
        ev = json.loads(line)
        now = time.monotonic()
        if ev.get("type") == "system" and ev.get("subtype") == "init":
            model = ev.get("model")
        elif ev.get("type") == "stream_event":
            inner = ev["event"]
            if inner.get("type") == "content_block_delta" and inner["delta"].get("type") == "text_delta":
                first = first or now
                text += inner["delta"].get("text", "")
            elif inner.get("type") == "message_stop":
                stop = now
        elif ev.get("type") == "result":
            cost = ev.get("total_cost_usd")
            if ev.get("is_error"):
                if "authenticate" in str(ev.get("result")).lower():  # every later turn would fail the same way
                    raise SystemExit(f"claude CLI sign-in failed: {str(ev.get('result'))[:200]}")
                text = text or f"ERROR: {str(ev.get('result'))[:200]}"
            break
    return {"text": text, "model": model, "cost": cost, "words": card_words(text),
            "first_token_s": round(first - t0, 2) if first else None,
            "total_s": round(stop - t0, 2) if stop else None}


async def cold(claude, model, system_file, cwd, prompts) -> list[dict]:
    sem = asyncio.Semaphore(COLD_CONCURRENCY)

    async def one(card: int, prompt: str) -> dict:
        async with sem:
            proc = await spawn(claude, model, system_file, cwd)
            row = await turn(proc, prompt)
            proc.stdin.close()
            await proc.wait()
        print(model, card, row["words"], flush=True)
        return {"variant": model, "card": card, **row}

    return await asyncio.gather(*[one(c, p) for c, p in prompts.items()])


async def warm(claude, model, system_file, cwd, prompts) -> list[dict]:
    proc = await spawn(claude, model, system_file, cwd)
    await turn(proc, "Reply exactly: SKIP")  # warm-up, not timed
    rows = []
    for card, prompt in prompts.items():
        row = await turn(proc, prompt)
        rows.append({"variant": model, "card": card, **row})
        print(model, card, row["first_token_s"], row["total_s"], flush=True)
        await asyncio.sleep(WARM_PAUSE_S)
    proc.stdin.close()
    await proc.wait()
    return rows


def summary(rows: list[dict]) -> None:
    for model in sorted({r["variant"] for r in rows}):
        group = [r for r in rows if r["variant"] == model]
        words = sorted(r["words"] for r in group)
        first = sorted(r["first_token_s"] for r in group if r["first_token_s"] is not None)
        p90 = lambda xs: xs[int(0.9 * len(xs))]
        print(f"{model}: n={len(group)} words median {statistics.median(words)} p90 {p90(words)}; "
              f"first token median {statistics.median(first)} p90 {p90(first)}; "
              f"errors {sum(r['text'].startswith('ERROR') or not r['text'] for r in group)}")


async def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("session", type=Path)
    ap.add_argument("--models", nargs="+", default=["claude-sonnet-5-5"])
    ap.add_argument("--mode", choices=["cold", "warm"], default="cold")
    ap.add_argument("--cards", type=lambda s: [int(c) for c in s.split(",")])
    ap.add_argument("--out", type=Path)
    ap.add_argument("--context-file", type=Path, help="optional reference text, matching the app")
    ap.add_argument("--memos", type=Path, help="output of scripts/replay_memo.py, replacing the logged State blocks")
    args = ap.parse_args()

    claude = find_claude()
    if not claude:
        raise SystemExit("claude CLI not found")
    memos = json.loads(args.memos.read_text(encoding="utf-8")) if args.memos else None
    prompts = last_prompts(args.session, args.cards or default_cards(), memos)
    with tempfile.TemporaryDirectory() as tmp:
        cwd = Path(tmp)
        system_file = cwd / "system.md"
        system_file.write_text(build_system_prompt(args.context_file), encoding="utf-8")
        run = cold if args.mode == "cold" else warm
        groups = await asyncio.gather(*[run(claude, m, system_file, cwd, prompts) for m in args.models])
    rows = [r for group in groups for r in group]
    summary(rows)
    if args.out:
        args.out.write_text(json.dumps(rows, indent=1), encoding="utf-8")


if __name__ == "__main__":
    asyncio.run(main())
