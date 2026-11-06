"""Replay a recorded meeting through the Jev gate and estimate cost.

1. Deepgram prerecorded transcription with diarization (cached next to the audio).
2. The speaker who asks the most questions is the speaker; everyone else
   counts as the user.
3. Utterances are replayed on a simulated clock through the real Director and
   the real Jev gate. A SimDispatcher stands in for Claude: each card's answer
   is the user's recorded reply, so card summaries look realistic.

Run: .venv\\Scripts\\python -u spikes\\replay_meeting.py <audio> [<audio> ...] [--report out.md]
"""

import asyncio
import json
import os
import statistics
import sys
import time
from collections import Counter
from pathlib import Path

import httpx
from dotenv import load_dotenv

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from copilot.cards import Card, Section, TextBlock  # noqa: E402
from copilot.director import Director  # noqa: E402
from copilot.jev_gate import PRICE_PER_INPUT_TOKEN, JevGate  # noqa: E402
from copilot.screen_context import ScreenSnapshot  # noqa: E402
from copilot.transcript import Transcript  # noqa: E402

ROOT = Path(__file__).resolve().parent.parent
load_dotenv(ROOT / ".env")
LISTEN = "https://api.deepgram.com/v1/listen"
STREAM_SECONDS = 4.0  # a simulated answer counts as in flight this long after its question


def transcribe(audio: Path) -> list[dict]:
    cache = audio.with_suffix(".deepgram.json")
    if cache.exists():
        data = json.loads(cache.read_text(encoding="utf-8"))
    else:
        params = {"model": "nova-3", "diarize": "true", "utterances": "true", "smart_format": "true",
                  "punctuate": "true", "utt_split": "0.8"}
        r = httpx.post(LISTEN, params=params, content=audio.read_bytes(), timeout=600,
                       headers={"Authorization": f"Token {os.environ['DEEPGRAM_API_KEY']}",
                                "Content-Type": "audio/mpeg"})
        r.raise_for_status()
        data = r.json()
        cache.write_text(json.dumps(data), encoding="utf-8")
    return [{"start": u["start"], "end": u["end"], "speaker": u.get("speaker", 0), "text": u["transcript"]}
            for u in data["results"]["utterances"] if u["transcript"].strip()]


class SimClock:
    def __init__(self) -> None:
        self.now = 0.0

    def __call__(self) -> float:
        return self.now


class SimDispatcher:
    """Just enough of Dispatcher for the Director: cards, in-flight, and the three ask paths."""

    def __init__(self, clock: SimClock) -> None:
        self.clock = clock
        self.cards: list[Card] = []
        self._asked: dict[int, float] = {}
        self.awaiting_reply: Card | None = None

    @property
    def inflight(self):
        live = [(c, self.clock() - self._asked[c.id]) for c in self.cards
                if self.clock() - self._asked[c.id] < STREAM_SECONDS]
        return max(live, key=lambda x: -x[1]) if live else None

    def _new(self, text: str) -> Card:
        card = Card(question=text, title=text[:60], state="done")
        card.sections = [Section(card.title)]
        self.cards.append(card)
        self._asked[card.id] = self.clock()
        self.awaiting_reply = card
        return card

    async def ask(self, text, images=()):
        return self._new(text)

    async def ask_routed(self, text, images=(), parent=None):
        if parent is None:
            return self._new(text)
        parent.sections.append(Section(text[:60], followup=True))
        self._asked[parent.id] = self.clock()
        self.awaiting_reply = parent
        return parent

    async def combine_into(self, card, text, images=()):
        card.question = f"{card.question} {text}"
        self._asked[card.id] = self.clock()
        return card

    def user_replied(self, text: str) -> None:
        card = self.awaiting_reply
        if card and card.sections and not card.sections[-1].blocks:
            card.sections[-1].blocks.append(TextBlock(text[:240]))


class CallScreen:
    snapshot = ScreenSnapshot("ms-teams.exe", "Meeting | Microsoft Teams", "Mute  Camera  Share  Leave")


def pick_speaker(utterances: list[dict]) -> int:
    """Highest share of utterances ending in a question (a raw count picks a user who says "right?")."""
    totals = Counter(u["speaker"] for u in utterances)
    asks = Counter(u["speaker"] for u in utterances if u["text"].rstrip().endswith("?"))
    return max((s for s in totals if totals[s] >= 10), key=lambda s: asks[s] / totals[s])


async def replay(audio: Path, report: list[str], speaker: int | None = None) -> dict:
    utterances = transcribe(audio)
    if speaker is None:
        speaker = pick_speaker(utterances)
    clock = SimClock()
    sim = SimDispatcher(clock)
    gate = JevGate(os.environ["TYPESAFE_API_KEY"], timeout=5.0)
    await gate.warm()
    director = Director(sim, gate, Transcript(clock=clock), screen=CallScreen(), clock=clock,
                        meeting={"round": "mock meeting"}, timers=False)
    logged = 0
    report += [f"\n## {audio.name}\n", f"speaker = speaker {speaker}; "
               f"{len(utterances)} utterances, {utterances[-1]['end'] / 60:.1f} min\n",
               "| t | action | type | parent | text |", "|---|---|---|---|---|"]
    latencies = []
    def log_new_decisions(at: float) -> None:
        nonlocal logged
        for d in director.decisions[logged:]:
            verdict = d.verdict
            if verdict and not d.action.startswith("flush:"):
                latencies.append(verdict.seconds)
            kind = f"{verdict.type} q={verdict.question_mass:.2f}" if verdict else "-"
            parent = f"#{d.card_id}" if d.card_id else ""
            report.append(f"| {at / 60:4.1f}m | {d.action} | {kind} | {parent} | {d.text.replace('|', '/')[:110]} |")
        logged = len(director.decisions)

    for u in utterances:
        clock.now = u["start"]
        await director.flush_if_stale()  # the silence before this utterance may have ended a hold
        if u["speaker"] == speaker:
            director.speaker_active(u["end"])  # live, interim transcripts keep this fresh to the final
        clock.now = u["end"]
        if u["speaker"] != speaker:
            await director.user_spoke(u["text"])
            sim.user_replied(u["text"])
        else:
            await director.speaker_said(u["text"])
        log_new_decisions(u["end"])
    await director.flush_held()
    log_new_decisions(utterances[-1]["end"])
    minutes = utterances[-1]["end"] / 60
    actions = Counter(d.action for d in director.decisions)
    await gate.close()
    return {"file": audio.name, "speaker": speaker, "minutes": minutes, "calls": gate.calls,
            "failures": gate.failures,
            "tokens": gate.input_tokens, "cost": gate.cost_usd, "actions": dict(actions),
            "p50": statistics.median(latencies) if latencies else 0.0,
            "p95": sorted(latencies)[int(len(latencies) * 0.95)] if latencies else 0.0,
            "cards": len(sim.cards)}


async def main() -> None:
    args = sys.argv[1:]
    out = None
    if "--report" in args:
        out = Path(args[args.index("--report") + 1])
        args = args[:args.index("--report")]
    report = ["# Jev gate replay", ""]
    results = []
    for arg in args:
        path, _, speaker = arg.partition("::")  # file.mp3::1 forces the speaker's speaker id
        t0 = time.perf_counter()
        res = await replay(Path(path), report, int(speaker) if speaker else None)
        res["wall"] = time.perf_counter() - t0
        results.append(res)
        print(f"{res['file']} (speaker speaker {res['speaker']}): {res['minutes']:.1f} min, "
              f"{res['calls']} gate calls "
              f"({res['failures']} failed), {res['tokens']} tokens "
              f"({res['tokens'] / max(1, res['calls']):.0f}/call), ${res['cost']:.5f}, "
              f"jev p50 {res['p50']:.2f}s p95 {res['p95']:.2f}s, cards {res['cards']}, actions {res['actions']}")
    minutes = sum(r["minutes"] for r in results)
    calls = sum(r["calls"] for r in results)
    tokens = sum(r["tokens"] for r in results)
    per_hour_calls = calls / minutes * 60
    per_hour_tokens = tokens / minutes * 60
    summary = (f"\n## totals\n\n{minutes:.1f} min of meeting, {calls} gate calls, {tokens} input tokens, "
               f"${tokens * PRICE_PER_INPUT_TOKEN:.5f}.\n\nPer meeting hour: {per_hour_calls:.0f} calls, "
               f"{per_hour_tokens:,.0f} tokens, ${per_hour_tokens * PRICE_PER_INPUT_TOKEN:.4f}.")
    print(summary)
    report.append(summary)
    if out:
        out.write_text("\n".join(report), encoding="utf-8")
        print(f"report: {out}")


if __name__ == "__main__":
    asyncio.run(main())
