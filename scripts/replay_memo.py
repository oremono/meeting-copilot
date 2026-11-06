"""Rebuild a session's running memo with today's STATE_PROMPT, from the event batches it logged.

Usage:
  .venv\\Scripts\\python -u scripts\\replay_memo.py SESSION --since 17:25 --until 17:55 --out memos.json

Each logged `state` row holds the events one live update folded in. They go through the model in the same
batches, in one long-lived process that restarts every RESTART_AFTER turns as the app's memo worker does. The
memo starts empty apart from `facts`, as it does after a phase change, so what happened before --since is lost.

Pass the result to scripts\\replay_cards.py --memos, so cards are graded against today's memo and not that day's.
"""

import argparse
import asyncio
import json
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from copilot.state_keeper import STATE_PROMPT, parse_memo  # noqa: E402
from scripts.replay_cards import spawn, turn  # noqa: E402
from spikes.cli_probe import find_claude  # noqa: E402

RESTART_AFTER = 10


def load_window(session: Path, since: str, until: str) -> tuple[list[str], list[dict]]:
    """The facts known at --since, and the state and phase_change rows from there to --until. Times are HH:MM."""
    facts, rows = [], []
    with (session / "events.jsonl").open(encoding="utf-8") as fh:
        for line in fh:
            e = json.loads(line)
            if e["kind"] not in ("state", "phase_change"):
                continue
            clock = e["ts"][11:16]
            if clock < since:
                if e["kind"] == "state":
                    facts = e["memo"].get("facts") or []
            elif clock < until:
                rows.append(e)
    return facts, rows


def resume_from(rows: list[dict], done: list[dict]) -> list[dict]:
    """The rows still to replay after `done`, the memos an earlier run wrote. Its last memo is the starting point."""
    return [r for r in rows if r["ts"] > done[-1]["ts"]] if done else rows


async def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("session", type=Path)
    ap.add_argument("--since", required=True, help="HH:MM, inclusive")
    ap.add_argument("--until", required=True, help="HH:MM, exclusive")
    ap.add_argument("--model", default="claude-haiku-5-5")
    ap.add_argument("--out", type=Path, required=True)
    ap.add_argument("--max-cost", type=float, default=5.0, help="stop once the run has cost this many USD")
    ap.add_argument("--resume", action="store_true", help="continue from the memos already in --out")
    args = ap.parse_args()

    claude = find_claude()
    if not claude:
        raise SystemExit("claude CLI not found")
    facts, rows = load_window(args.session, args.since, args.until)
    out = json.loads(args.out.read_text(encoding="utf-8")) if args.resume else []
    rows = resume_from(rows, out)
    updates = sum(r["kind"] == "state" for r in rows)
    print(f"{updates} updates to run, {len(out)} already done", flush=True)

    memo: dict = out[-1]["memo"] if out else {"stage": "other", "facts": facts}
    spent, proc_cost, turns, failures, done_before = 0.0, 0.0, 0, 0, len(out)
    t0 = time.monotonic()
    with tempfile.TemporaryDirectory() as tmp:
        cwd = Path(tmp)
        system_file = cwd / "state.md"
        system_file.write_text(STATE_PROMPT, encoding="utf-8")
        proc = await spawn(claude, args.model, system_file, cwd)
        for row in rows:
            if row["kind"] == "phase_change":
                memo = {"stage": "other", "facts": memo.get("facts") or []}
                continue
            if turns == RESTART_AFTER:
                proc.stdin.close()
                await proc.wait()
                spent += proc_cost
                proc_cost, turns = 0.0, 0
                if spent >= args.max_cost:
                    print(f"stopped at the cost cap: ${spent:.2f}", flush=True)
                    break
                proc = await spawn(claude, args.model, system_file, cwd)
            msg = f"Memo: {json.dumps(memo, ensure_ascii=False)}\n\nNew events:\n" + "\n".join(row["events"])
            reply = await turn(proc, msg)
            turns += 1
            proc_cost = max(proc_cost, reply["cost"] or 0.0)  # the CLI's figure is a running total per process
            parsed = parse_memo(reply["text"])
            if parsed is None:
                failures += 1
                print(row["ts"][11:19], "no memo JSON:", reply["text"][:120], flush=True)
                continue
            memo = parsed
            out.append({"ts": row["ts"], "memo": memo, "first_token_s": reply["first_token_s"]})
            if (len(out) - done_before) % 20 == 0:
                print(f"{len(out) - done_before}/{updates} in {time.monotonic() - t0:.0f} s", flush=True)
        else:
            proc.stdin.close()
            await proc.wait()
            spent += proc_cost
    args.out.write_text(json.dumps(out, indent=1, ensure_ascii=False), encoding="utf-8")
    print(f"done: {len(out)} memos, {failures} unparsed, cost ${spent:.2f}, {time.monotonic() - t0:.0f} s", flush=True)


if __name__ == "__main__":
    asyncio.run(main())
