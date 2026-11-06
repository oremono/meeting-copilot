"""Replay recorded speech snapshots with current prompts through the real app workers.

This checks acceptance and output format, not technical accuracy or audio timing.
Old generated memos and prompt wrappers are rebuilt; recorded speech is preserved.
"""

import argparse
import asyncio
import json
import os
import re
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from copilot.cards import Card  # noqa: E402
from copilot.dispatcher import Dispatcher, Request  # noqa: E402
from copilot.layout import LAYOUT_PROMPT, draw_grid, parse_placement  # noqa: E402
from copilot.llm.prompt import build_system_prompt  # noqa: E402
from copilot.llm.protocol import TextDelta, TurnResult, WorkerError  # noqa: E402
from copilot.llm.worker import ClaudeWorker  # noqa: E402
from copilot.state_keeper import STATE_PROMPT, StateKeeper, parse_memo  # noqa: E402


class ProbeWorker(ClaudeWorker):
    def _on_line(self, raw):
        event = json.loads(raw)
        if event.get("type") == "system" and event.get("subtype") == "init":
            self.resolved_model = event.get("model")
        super()._on_line(raw)


def snapshots(session, cards):
    keeper = StateKeeper(None)
    keeper._kick = lambda force_screen=False: None
    found = {}
    for line in (session / "events.jsonl").read_text(encoding="utf-8").splitlines():
        event = json.loads(line)
        if event["kind"] == "phase_change":
            keeper.reset_phase()
        elif event["kind"] == "heard":
            keeper.heard(event["speaker"], event["text"])
        elif event["kind"] == "ask" and event["card"] in cards:
            found[event["card"]] = (event["prompt"].rsplit("\n\nQuestion: ", 1)[-1],
                                    [row[:] for row in keeper.turns], event["images"])
    missing = set(cards) - found.keys()
    if missing:
        raise ValueError(f"Missing cards: {sorted(missing)}")
    return found


async def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("session", type=Path)
    ap.add_argument("--claude", required=True)
    ap.add_argument("--model", default="haiku")
    ap.add_argument("--cards", default="44,45,54,69,70,71,72,73,75,76,78,79,80,81,84,85,86,87")
    ap.add_argument("--out", required=True, type=Path)
    ap.add_argument("--layout-image", type=Path)
    args = ap.parse_args()
    args.out.mkdir(parents=True, exist_ok=False)
    chat = os.environ.get("CODEX_THREAD_ID", "unknown")
    agent_log = args.out / f"CLAUDE_AGENT_LOG_CHAT_{chat}_RUN_{args.out.name}.md"
    records = []

    def log(status, detail):
        with agent_log.open("a", encoding="utf-8") as f:
            f.write(f"\n## {datetime.now(timezone.utc).isoformat()} - haiku - runtime verification\n"
                    f"Status: {status}\n{detail}\n")

    prompts = {"A": build_system_prompt(), "S": STATE_PROMPT, "L": LAYOUT_PROMPT}
    workers = {name: ProbeWorker(name, system_prompt=prompt, workdir=ROOT / "workdir",
                                model=args.model, max_turns=20, claude_path=args.claude)
               for name, prompt in prompts.items() if name != "L" or args.layout_image}
    for name, prompt in prompts.items():
        (args.out / f"system-{name}.txt").write_text(prompt, encoding="utf-8")

    async def turn(worker, label, prompt, images=()):
        await worker.wait_ready(120)
        start = time.monotonic()
        row = {"label": label, "requested_model": args.model, "prompt": prompt, "images": len(images)}
        try:
            response = await worker.send(prompt, images)
            chunks = []
            async with asyncio.timeout(120):
                async for event in response:
                    if isinstance(event, TextDelta):
                        chunks.append(event.text)
                    elif isinstance(event, WorkerError):
                        raise RuntimeError(event.message)
                    elif isinstance(event, TurnResult) and not event.ok:
                        raise RuntimeError(event.error)
            row.update(text="".join(chunks), seconds=round(time.monotonic() - start, 2),
                       model=getattr(worker, "resolved_model", None))
        except Exception as exc:
            row["error"] = f"{type(exc).__name__}: {exc}"
        records.append(row)
        (args.out / "results.json").write_text(json.dumps(records, indent=2), encoding="utf-8")
        print(label, {k:v for k,v in row.items() if k not in ("prompt", "text")}, flush=True)
        log("Major step", f"{label}: {row.get('error', 'response recorded')}")
        return row

    log("Started", "Exact app workers; current prompts; no tools or persisted CLI sessions.")
    try:
        await asyncio.gather(*(w.start() for w in workers.values()))
        missing_images = 0
        for card, (question, turns, images) in snapshots(args.session, [int(c) for c in args.cards.split(",")]).items():
            missing_images += images
            keeper = StateKeeper(None)
            keeper.turns = turns
            state_prompt = "Memo: {}\n\nNew events:\n" + "\n".join(f"{who}: {text}" for who,text in turns)
            state = await turn(workers["S"], f"memo-{card}", state_prompt)
            memo = parse_memo(state.get("text", ""))
            state["valid_memo"] = memo is not None
            if memo is None:
                raise RuntimeError(f"Memo {card} was not valid JSON; see recorded response")
            keeper.memo = memo
            keeper._memo_covers = keeper._heard_count
            dispatcher = Dispatcher([], None, context=keeper.context)
            request = Request(Card(question=question), question, [], 0, routed="new")
            answer = await turn(workers["A"], f"card-{card}", dispatcher._compose(request, False))
            answer["valid_card"] = bool(re.match(r"@@(?:NEW|CONT)\b", answer.get("text", "")))
        if args.layout_image:
            import io
            from PIL import Image
            buf = io.BytesIO()
            draw_grid(Image.open(args.layout_image)).save(buf, format="PNG")
            layout = await turn(workers["L"], "layout", "Place the two windows on this screenshot.", [buf.getvalue()])
            try:
                layout["valid_layout"] = parse_placement(layout.get("text", "")) is not None
            except ValueError:
                layout["valid_layout"] = False
        summary = {"requested_model":args.model, "records":len(records),
                   "errors":sum("error" in r for r in records),
                   "invalid_formats":sum(not r.get("valid_memo",r.get("valid_card",r.get("valid_layout",True))) for r in records),
                   "resolved_models":sorted({r["model"] for r in records if r.get("model")}),
                   "original_images_unavailable":missing_images,
                   "scope":"Recorded speech snapshots; regenerated memos; original per-question images unavailable; separate saved-screen check; no audio, UI or technical-accuracy grading"}
        (args.out / "summary.json").write_text(json.dumps(summary,indent=2),encoding="utf-8")
        print(json.dumps(summary),flush=True)
        log("Complete", json.dumps(summary))
    except Exception as exc:
        log("Blocked", f"{type(exc).__name__}: {exc}")
        raise
    finally:
        await asyncio.gather(*(w.stop() for w in workers.values()), return_exceptions=True)
        (args.out / "results.json").write_text(json.dumps(records,indent=2),encoding="utf-8")


if __name__ == "__main__":
    asyncio.run(main())
