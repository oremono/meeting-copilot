"""Messy-speaker test: clips of real mock meetings through STT, the Jev gate and a Haiku judge.

clips.json lists clips ({"video", "start", "end", "questions": [what the speaker asks]}); audio
is <audio_dir>/<video>.m4a. For each clip and each STT language:
1. Deepgram prerecorded on the WHOLE video, diarized, with that language and the app's keyterms
   (cached as JSON); diarizing a short clip alone sometimes merged both speakers into one;
2. the clip's utterances are cut from that by time;
3. the speaker asking the most questions over the whole video is the speaker; the clip replays on
   a simulated clock through the real Director and Jev gate (SimDispatcher stands in for Claude);
4. a Haiku judge (claude CLI) scores each expected question: heard clearly? picked up as a card,
   follow-up or merge, or missed? It also counts spurious cards.

Run: .venv\\Scripts\\python -u spikes\\replay_clips.py <clips.json> <audio_dir> [--langs en,en-IN] [--report out.md]
"""

import asyncio
import json
import os
import re
import sys
from pathlib import Path

import httpx
from dotenv import load_dotenv

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
sys.path.insert(0, str(Path(__file__).resolve().parent))
from copilot.console import WORKDIR  # noqa: E402
from copilot.director import Director  # noqa: E402
from copilot.jev_gate import JevGate  # noqa: E402
from copilot.llm.protocol import MessageStop, TextDelta, TurnResult  # noqa: E402
from copilot.llm.worker import ClaudeWorker  # noqa: E402
from copilot.stt.deepgram import MEETING_KEYTERMS  # noqa: E402
from copilot.transcript import Transcript  # noqa: E402
from replay_meeting import CallScreen, SimClock, SimDispatcher  # noqa: E402

ROOT = Path(__file__).resolve().parent.parent
load_dotenv(ROOT / ".env")
LISTEN = "https://api.deepgram.com/v1/listen"

JUDGE_PROMPT = """You grade an meeting copilot. It listens to the SPEAKER and should turn every
question or request the speaker makes into a card (or a follow-up on an earlier card).
You get: the questions the speaker really asked (from a reference transcript), the copilot's
speech-to-text of the clip with speaker labels, and the copilot's decisions.
Reply with ONLY JSON:
{"questions": [{"q": <index>, "heard": true|false, "picked": "card"|"followup"|"merged"|"missed"|"ignored", "note": "<under 12 words>"}],
 "spurious_cards": <cards made from user speech or non-questions>, "summary": "<under 25 words>"}
heard = the copilot's transcript contains that question intelligibly (meaning preserved).
picked = how the copilot's decisions handled it. Decision meanings: "new" = a card; "followup" = a
follow-up section on a card; "combine" = merged into the card in progress; "fallback" = ALSO answered as a
card (by a backup rule); "hold" = still waiting for more words (not yet answered); "ignore" = dropped.
A "flush:X" decision is exactly the same as X (flush:fallback and flush:new are cards; flush:ignore is
dropped). A question counts as handled if ANY decision whose text contains it is new, followup,
combine or fallback (with or without "flush:"), even when it shares that card with other questions.
Use exactly one of: card, followup, merged, missed, ignored."""


def secs(mmss: str) -> int:
    m, s = mmss.split(":")
    return int(m) * 60 + int(s)


def transcribe(audio: Path, language: str) -> list[dict]:
    """The whole video, diarized: a 2-minute clip alone was sometimes heard as one speaker."""
    cache = audio.with_suffix(f".{language}.json")
    if cache.exists():
        data = json.loads(cache.read_text(encoding="utf-8"))
    else:
        params = [("model", "nova-3"), ("language", language), ("diarize", "true"), ("utterances", "true"),
                  ("smart_format", "true"), ("punctuate", "true"), ("utt_split", "0.8")]
        params += [("keyterm", t) for t in MEETING_KEYTERMS]
        r = httpx.post(LISTEN, params=params, content=audio.read_bytes(), timeout=900,
                       headers={"Authorization": f"Token {os.environ['DEEPGRAM_API_KEY']}",
                                "Content-Type": "audio/mp4"})
        if r.status_code != 200:
            raise RuntimeError(f"Deepgram {language}: {r.status_code} {r.text[:300]}")
        data = r.json()
        cache.write_text(json.dumps(data), encoding="utf-8")
    return [{"start": u["start"], "end": u["end"], "speaker": u.get("speaker", 0), "text": u["transcript"]}
            for u in data["results"]["utterances"] if u["transcript"].strip()]


def pick_speaker(utts: list[dict]) -> int:
    """Over the whole video: the speaker (with 10+ utterances) whose utterances most often end in '?'."""
    speakers = {u["speaker"] for u in utts}
    def score(s):
        mine = [u for u in utts if u["speaker"] == s]
        return (len(mine) >= 10, sum(u["text"].rstrip().endswith("?") for u in mine) / len(mine))
    return max(speakers, key=score)


async def replay(utts: list[dict], speaker: int, gate: JevGate) -> list[dict]:
    clock = SimClock()
    sim = SimDispatcher(clock)
    director = Director(sim, gate, Transcript(clock=clock), screen=CallScreen(), clock=clock,
                        meeting={"round": "mock meeting"}, timers=False)
    for u in utts:
        clock.now = u["start"]
        await director.flush_if_stale()
        if u["speaker"] == speaker:
            director.speaker_active(u["end"])
        clock.now = u["end"]
        if u["speaker"] != speaker:
            await director.user_spoke(u["text"])
            sim.user_replied(u["text"])
        else:
            await director.speaker_said(u["text"])
    await director.flush_held()
    return [{"action": d.action, "card": d.card_id, "text": d.text,
             "type": d.verdict.type if d.verdict else None} for d in director.decisions]


async def judge(worker: ClaudeWorker, clip: dict, utts: list[dict], speaker: int, decisions: list[dict]) -> dict:
    lines = [f"{'SPEAKER' if u['speaker'] == speaker else 'USER'}: {u['text']}" for u in utts]
    msg = ("Reference questions:\n" + "\n".join(f"{i}. {q}" for i, q in enumerate(clip["questions"]))
           + "\n\nCopilot transcript:\n" + "\n".join(lines)
           + "\n\nCopilot decisions (action, card, text):\n"
           + "\n".join(f"- {d['action']} #{d['card']}: {d['text']}" for d in decisions))
    turn = await worker.send(msg)
    text = []
    async for ev in turn:
        if isinstance(ev, TextDelta):
            text.append(ev.text)
        elif isinstance(ev, (MessageStop, TurnResult)):
            break
    raw = "".join(text)
    m = re.search(r"\{.*\}", raw, re.S)
    return json.loads(m.group(0)) if m else {"questions": [], "spurious_cards": None, "summary": raw[:120]}


async def main() -> None:
    args = sys.argv[1:]
    langs = ["en", "en-IN"]
    if "--langs" in args:
        langs = args[args.index("--langs") + 1].split(",")
    out = Path(args[args.index("--report") + 1]) if "--report" in args else None
    clips = json.loads(Path(args[0]).read_text(encoding="utf-8"))
    audio_dir = Path(args[1])
    gate = JevGate(os.environ["TYPESAFE_API_KEY"], timeout=5.0)
    await gate.warm()
    worker = ClaudeWorker("J", system_prompt=JUDGE_PROMPT, workdir=WORKDIR, model="haiku", max_turns=40)
    await worker.start()
    report, totals = ["# Messy-speaker clip test", ""], {lang: [0, 0, 0, 0] for lang in langs}
    for clip in clips:
        audio = audio_dir / f"{clip['video']}.m4a"
        report.append(f"## {clip['video']} {clip['start']}-{clip['end']}: {clip['why']}\n")
        for lang in langs:
            try:
                full = transcribe(audio, lang)
            except RuntimeError as exc:
                report.append(f"- **{lang}**: {exc}\n")
                print(exc)
                continue
            speaker = pick_speaker(full)
            t0, t1 = secs(clip["start"]), secs(clip["end"])
            utts = [u for u in full if u["end"] > t0 and u["start"] < t1]
            decisions = await replay(utts, speaker, gate)
            verdict = await judge(worker, clip, utts, speaker, decisions)
            qs = verdict.get("questions", [])
            heard = sum(bool(q.get("heard")) for q in qs)
            picked = sum(q.get("picked") in ("card", "followup", "merged", "picked") for q in qs)
            n = len(clip["questions"])
            t = totals[lang]
            t[0] += heard; t[1] += picked; t[2] += n; t[3] += verdict.get("spurious_cards") or 0
            line = (f"{lang:5} heard {heard}/{n}, picked up {picked}/{n}, spurious {verdict.get('spurious_cards')}, "
                    f"speaker=speaker {speaker} of {len({u['speaker'] for u in utts})} Â· {verdict.get('summary')}")
            print(f"{clip['video']} {clip['start']}: {line}", flush=True)
            report += [f"**{line}**\n", "| q | heard | picked | note |", "|---|---|---|---|"]
            report += [f"| {q.get('q')} | {q.get('heard')} | {q.get('picked')} | {q.get('note')} |" for q in qs]
            report += ["", "<details><summary>decisions</summary>\n"]
            report += [f"- {d['action']} {d['type'] or ''} #{d['card']}: {d['text']}" for d in decisions]
            report += ["\n</details>\n"]
    report.append("## totals\n")
    for lang, (h, p, n, s) in totals.items():
        line = f"{lang}: heard {h}/{n}, picked up {p}/{n}, spurious cards {s}"
        print(line)
        report.append(f"- {line}")
    await worker.stop()
    await gate.close()
    if out:
        out.write_text("\n".join(report), encoding="utf-8")


if __name__ == "__main__":  # eval_cards.py imports the transcript helpers
    asyncio.run(main())
