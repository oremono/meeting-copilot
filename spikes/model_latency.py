"""Card latency by model: the real card prompt on warm claude CLI workers, first token and total.

Decides whether hard questions can be routed to Sonnet (issue #1, item 6). The worker already runs with
MAX_THINKING_TOKENS=0; if Sonnet still thinks, its first token shows it.

Run: .venv\\Scripts\\python -u spikes\\model_latency.py [--models haiku,sonnet] [--rounds 2]
"""

import asyncio
import statistics
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from copilot.console import WORKDIR  # noqa: E402
from copilot.llm.prompt import build_system_prompt  # noqa: E402
from copilot.llm.protocol import MessageStop, TextDelta, TurnResult  # noqa: E402
from copilot.llm.worker import ClaudeWorker  # noqa: E402

STATE = ("State:\nstage: coding\nseed: why maxFreq never needs to decrease\nproblem: longest substring of one "
         "letter after k replacements\napproach: sliding window with frequency map and maxFreq\n\n"
         "Conversation, last 3 turns (latest last; I = speaker, You = user):\n"
         "I: So what's your approach?\nYou: A sliding window, shrink while length minus maxFreq exceeds k.\n")
PROMPTS = [
    "(Gate: this is a question for the user. Answer it, do not SKIP.)\nQuestion: when you shrink from the "
    "left, how do you maintain the max frequency if that letter leaves the window?",
    "(Gate: this is a question for the user. Answer it, do not SKIP.)\nQuestion: what's the time and space "
    "complexity of this?",
    "(Gate: this is a question for the user. Answer it, do not SKIP.)\nQuestion: how would you design a rate "
    "limiter for an API used by a million users?",
    "(Gate: this is a question for the user. Answer it, do not SKIP.)\nQuestion: tell me about a time you "
    "disagreed with a teammate.",
]


async def card(worker: ClaudeWorker, text: str) -> tuple[float, float, int]:
    await worker.wait_ready(60)
    t0 = time.perf_counter()
    turn = await worker.send(text)
    first, words = None, 0
    async for ev in turn:
        if isinstance(ev, TextDelta):
            first = first or time.perf_counter() - t0
            words += len(ev.text.split())
        elif isinstance(ev, (MessageStop, TurnResult)):
            break
    return first or 0.0, time.perf_counter() - t0, words


async def main() -> None:
    args = sys.argv[1:]
    models = args[args.index("--models") + 1].split(",") if "--models" in args else ["haiku", "sonnet"]
    rounds = int(args[args.index("--rounds") + 1]) if "--rounds" in args else 2
    prompt = build_system_prompt()
    for model in models:
        w = ClaudeWorker(model[0].upper(), system_prompt=prompt, workdir=WORKDIR, model=model, max_turns=40)
        t0 = time.perf_counter()
        await w.start()
        warm = time.perf_counter() - t0
        firsts, totals = [], []
        for _ in range(rounds):
            for p in PROMPTS:
                f, t, n = await card(w, f"{STATE}\n{p}")
                firsts.append(f)
                totals.append(t)
                print(f"{model:7} first {f:5.2f}s total {t:5.2f}s words {n:3}  {p.split('Question: ')[1][:50]}",
                      flush=True)
        print(f"== {model}: warm-up {warm:.1f}s | first token p50 {statistics.median(firsts):.2f}s "
              f"max {max(firsts):.2f}s | total p50 {statistics.median(totals):.2f}s max {max(totals):.2f}s\n")
        await w.stop()


asyncio.run(main())
