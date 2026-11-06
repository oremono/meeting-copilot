"""Card quality, old vs new: the same triggers answered by the previous prompt (question only) and the
current one (state memo + conversation + next-move format), judged blind by Sonnet.

Triggers: speaker questions inside each clip of clips.json (the cached full-video Deepgram JSON
that spikes/replay_clips.py wrote), plus screenshot fixtures given as --shot <png>. For a clip
trigger the memo comes from one state-keeper call over the 6 minutes before it, like the live keeper.

Run: .venv\\Scripts\\python -u spikes\\eval_cards.py <clips.json> <audio_dir> [--shot a.png ...] [--report out.md]
"""

import asyncio
import json
import random
import re
import subprocess
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
sys.path.insert(0, str(Path(__file__).resolve().parent))
from copilot.console import WORKDIR  # noqa: E402
from copilot.llm.prompt import RULES as NEW_RULES  # noqa: E402
from copilot.llm.protocol import MessageStop, TextDelta, TurnResult  # noqa: E402
from copilot.llm.worker import ClaudeWorker  # noqa: E402
from copilot.main import SCREENSHOT_PROMPT as NEW_SCREENSHOT  # noqa: E402
from copilot.state_keeper import STATE_PROMPT, memo_text, parse_memo  # noqa: E402
from replay_clips import pick_speaker, secs, transcribe  # noqa: E402

ROOT = Path(__file__).resolve().parent.parent
OLD_REV = "66ee541"  # the last commit with the question-only prompt
OLD_SCREENSHOT = ("This is a screenshot of my screen during the meeting. Answer the problem or question shown "
                  "in it. For a coding problem, follow the coding answer format. First check the editor: if I've "
                  "started writing code there, complete my code from where I stopped instead of writing a new "
                  "solution.")

JUDGE = """You judge cards from an meeting copilot. A user glances at the card for two seconds
during a live meeting and cannot reply to it. You get the situation (the conversation so far, from
speech-to-text, and/or a screenshot) and two cards, A and B, for the same moment.
Score each card 1-5 on:
- specific: grounded in THIS meeting (their problem, names, approach), not generic
- actionable: tells them exactly what to say or type next
- glanceable: short enough to use in two seconds
- clean: no screen description, no restating the question, no questions back, no filler
- correct: technically right
A card that is exactly "SKIP" is right when nothing needs a response (score it 5 on every axis then)
and wrong when the speaker asked something (score it 1).
Reply with ONLY JSON: {"A": {"specific": n, "actionable": n, "glanceable": n, "clean": n, "correct": n},
"B": {...}, "better": "A"|"B"|"tie", "why": "<under 20 words>"}"""

# live, the gate routes speaker questions and the dispatcher adds this note; clip triggers are those
GATE_NOTE = "(Gate: this is a question for the user. Answer it, do not SKIP.)"
AXES = ("specific", "actionable", "glanceable", "clean", "correct")


def old_rules() -> str:
    src = subprocess.run(["git", "show", f"{OLD_REV}:copilot/llm/prompt.py"], cwd=ROOT, capture_output=True,
                         text=True, encoding="utf-8", check=True).stdout
    ns: dict = {}
    exec(compile(src, "old_prompt", "exec"), ns)
    return ns["RULES"]


async def ask(worker: ClaudeWorker, text: str, images: list[bytes] = ()) -> str:
    await worker.wait_ready(60)  # max_turns=1: a fresh process per scenario, so nothing carries over
    turn = await worker.send(text, list(images))
    out = []
    async for ev in turn:
        if isinstance(ev, TextDelta):
            out.append(ev.text)
        elif isinstance(ev, (MessageStop, TurnResult)):
            break
    return "".join(out).strip()


def label(u: dict, speaker: int) -> str:
    return f"{'I' if u['speaker'] == speaker else 'You'}: {u['text']}"


def clip_triggers(clips: list[dict], audio_dir: Path, per_clip: int = 2) -> list[dict]:
    out = []
    for clip in clips:
        full = transcribe(audio_dir / f"{clip['video']}.m4a", "en")
        speaker = pick_speaker(full)
        t0, t1 = secs(clip["start"]), secs(clip["end"])
        asks = [u for u in full if u["speaker"] == speaker and t0 <= u["start"] < t1 and "?" in u["text"]]
        for u in sorted(asks, key=lambda u: -len(u["text"]))[:per_clip]:
            before = [x for x in full if x["end"] <= u["start"]]
            out.append({"name": f"{clip['video']} {u['start'] / 60:.1f}m",
                        "question": u["text"],
                        "history": [label(x, speaker) for x in before if x["start"] >= u["start"] - 360],
                        "conversation": [label(x, speaker) for x in before[-8:]],
                        "images": []})
    return out


async def main() -> None:
    args = sys.argv[1:]
    out = Path(args[args.index("--report") + 1]) if "--report" in args else None
    shots = [Path(args[i + 1]) for i, a in enumerate(args) if a == "--shot"]
    clips = json.loads(Path(args[0]).read_text(encoding="utf-8"))
    triggers = clip_triggers(clips, Path(args[1]))
    triggers += [{"name": f"screenshot {p.name}", "question": None, "history": [], "conversation": [],
                  "images": [p.read_bytes()]} for p in shots]

    state = ClaudeWorker("S", system_prompt=STATE_PROMPT, workdir=WORKDIR, model="haiku", max_turns=1)
    old = ClaudeWorker("O", system_prompt=old_rules(), workdir=WORKDIR, model="haiku", max_turns=1)
    new = ClaudeWorker("N", system_prompt=NEW_RULES, workdir=WORKDIR, model="haiku", max_turns=1)
    judge = ClaudeWorker("R", system_prompt=JUDGE, workdir=WORKDIR, model="sonnet", max_turns=1)
    await asyncio.gather(state.start(), old.start(), new.start(), judge.start())

    report, totals, wins = ["# Card quality: old vs new", ""], {"old": [], "new": []}, {"old": 0, "new": 0, "tie": 0}
    for trig in triggers:
        memo = {}
        if trig["history"]:
            memo = parse_memo(await ask(state, "Memo: {}\n\nNew events:\n" + "\n".join(trig["history"]))) or {}
        q_old = trig["question"] or OLD_SCREENSHOT
        q_new = trig["question"] or NEW_SCREENSHOT
        ctx = []
        if memo:
            ctx.append("State:\n" + memo_text(memo))
        if trig["conversation"]:
            ctx.append("Conversation (latest last; I = speaker, You = user):\n" + "\n".join(trig["conversation"]))
        card_old, card_new = await asyncio.gather(
            ask(old, f"Question: {q_old}", trig["images"]),
            ask(new, "\n\n".join([*ctx, *([GATE_NOTE] if trig["question"] else []), f"Question: {q_new}"]),
                trig["images"]))
        flip = random.random() < 0.5
        a, b = (card_new, card_old) if flip else (card_old, card_new)
        situation = ("Conversation so far:\n" + "\n".join(trig["conversation"]) + f"\n\nThe speaker just said: "
                     f"{trig['question']}") if trig["question"] else "The user pressed the screenshot button (attached)."
        raw = await ask(judge, f"{situation}\n\nCard A:\n{a}\n\nCard B:\n{b}", trig["images"])
        m = re.search(r"\{.*\}", raw, re.S)
        v = json.loads(m.group(0)) if m else {}
        s_old, s_new = (v.get("B", {}), v.get("A", {})) if flip else (v.get("A", {}), v.get("B", {}))
        better = {"A": "new" if flip else "old", "B": "old" if flip else "new"}.get(v.get("better"), "tie")
        wins[better] += 1
        mean = lambda s: sum(s.get(k, 0) for k in AXES) / len(AXES)  # noqa: E731
        totals["old"].append(s_old)
        totals["new"].append(s_new)
        line = f"{trig['name']}: old {mean(s_old):.1f} vs new {mean(s_new):.1f} -> {better} · {v.get('why')}"
        print(line, flush=True)
        report += [f"## {trig['name']}", f"**{line}**", "", f"Question: {trig['question'] or '(screenshot)'}", "",
                   "State memo:", "```", memo_text(memo) or "(none)", "```", "OLD card:", "```", card_old, "```",
                   "NEW card:", "```", card_new, "```", ""]
    summary = ["## totals", f"wins: {wins}"]
    for k in AXES:
        o = sum(s.get(k, 0) for s in totals["old"]) / max(1, len(totals["old"]))
        n = sum(s.get(k, 0) for s in totals["new"]) / max(1, len(totals["new"]))
        summary.append(f"- {k}: old {o:.2f} -> new {n:.2f}")
    print("\n".join(summary))
    report += summary
    await asyncio.gather(state.stop(), old.stop(), new.stop(), judge.stop())
    if out:
        out.write_text("\n".join(report), encoding="utf-8")


asyncio.run(main())
