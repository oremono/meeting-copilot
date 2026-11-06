"""Probe Jev as the gating model: latency and verdicts on labelled meeting moments.

Each scenario is a full context packet (transcript window incl. the user's
own speech, open cards, in-flight answer, screen) plus the seven gate questions
in one request.

Run: .venv\\Scripts\\python -u spikes\\jev_probe.py [repeats]
"""

import json
import os
import statistics
import sys
import time
from pathlib import Path

import httpx
from dotenv import load_dotenv

ROOT = Path(__file__).resolve().parent.parent
load_dotenv(ROOT / ".env")
URL = "https://api.typesafe.ai/v1/systemone"
MODEL = "jev-1.14.0"

PALINDROME_CODE = """def is_palindrome(s):
    seen = {}
    left, right = 0, len(s) - 1
    while left < right:
        while left < right and not s[left].isalnum():
            left += 1"""

RATE = {"id": 1, "title": "Rate limiter design", "question": "How would you design a rate limiter for a public API?",
        "state": "done", "summary": "Token bucket per API key, counters in Redis, 429 when exceeded.",
        "has_code": False, "pinned": False}
PAL = {"id": 2, "title": "Palindrome check", "question": "Write a function that checks whether a string is a palindrome.",
       "state": "done", "summary": "Two pointers from both ends, skipping non-alphanumeric characters.",
       "has_code": True, "pinned": True}
CALL_SCREEN = {"app": "ms-teams.exe", "title": "Meeting with Priya | Microsoft Teams", "text": "Priya S.  Mute  Camera  Share  Leave"}
CODE_SCREEN = {"app": "chrome.exe", "title": "Palindrome - CoderPad", "text": PALINDROME_CODE}


def packet(latest, recent, cards, inflight, screen, gap):
    return {"transcript": {"latest": latest, "seconds_since_previous": gap, "recent": recent},
            "cards": cards, "inflight": inflight, "screen": screen,
            "meeting": {"role": "Senior backend engineer", "round": "technical"}}


def iv(t, text):
    return {"t": t, "speaker": "speaker", "text": text}


def me(t, text):
    return {"t": t, "speaker": "user", "text": text}


# (name, expected type, expected parent, packet)
SCENARIOS = [
    ("audio check", "small_talk", "none",
     packet("Can you hear me okay?", [], [], None, CALL_SCREEN, 30.0)),
    ("new design question", "new_question", "none",
     packet("How would you design a rate limiter for a public API?",
            [iv(-20, "Can you hear me okay?"), me(-17, "Yes, loud and clear.")], [], None, CALL_SCREEN, 12.0)),
    ("continuation while streaming", "continues_inflight", "card_1",
     packet("And how would it work across multiple servers?",
            [iv(-4, "How would you design a rate limiter for a public API?")],
            [{**RATE, "state": "answering"}], {"card_id": 1, "seconds_streaming": 2.1}, CALL_SCREEN, 1.6)),
    ("unfinished fragment", "incomplete", "none",
     packet("So, um, let's say you have", [iv(-30, "Okay, great.")], [RATE], None, CALL_SCREEN, 25.0)),
    ("about on-screen code", "about_screen_code", "card_2",
     packet("Why did you put a dictionary there? You don't seem to use it.",
            [iv(-60, "Write a function that checks whether a string is a palindrome."),
             me(-40, "I'll use two pointers and skip anything that isn't alphanumeric.")],
            [RATE, PAL], None, CODE_SCREEN, 35.0)),
    ("instruction", "instruction", "none",
     packet("Okay, go ahead and start coding whenever you're ready.",
            [iv(-15, "Write a function that checks whether a string is a palindrome.")],
            [RATE, PAL], None, CODE_SCREEN, 9.0)),
    ("behavioural", "new_question", "none",
     packet("Tell me about a time you disagreed with your manager.",
            [iv(-50, "And how would it work across multiple servers?"), me(-30, "We'd keep the counters in Redis.")],
            [RATE, PAL], None, CALL_SCREEN, 20.0)),
    ("follow-up on user's words", "followup", "card_1",
     packet("Can you elaborate on that? What happens if Redis goes down?",
            [iv(-40, "How would you design a rate limiter for a public API?"),
             me(-20, "I'd keep a token bucket per API key in Redis and return 429 when it's empty.")],
            [RATE], None, CALL_SCREEN, 3.0)),
]


def questions(cards):
    parent_options = {"none": "It does not build on any card in `cards`."}
    for c in cards:
        parent_options[f"card_{c['id']}"] = f"Builds on card {c['id']}: {c['title']} ({c['question']})"
    return {
        "type": {"type": "choice",
                 "instructions": "Classify the speaker's latest utterance `transcript.latest`, reading it in "
                                 "the context of `transcript.recent` (speaker and user speech), the open "
                                 "answer cards in `cards`, the answer streaming in `inflight`, and `screen`.",
                 "criteria": {
                     "new_question": "A new question or task for the user, not about any card in `cards`.",
                     "continues_inflight": "Finishes or extends the question being answered in `inflight` "
                                           "(the speaker paused mid-question or added a clause).",
                     "followup": "A follow-up that builds on an earlier question in `cards` or on what the "
                                 "user said in `transcript.recent`.",
                     "about_screen_code": "Asks about the code the user is writing, shown in `screen.text`.",
                     "instruction": "Tells the user what to do (start coding, share screen, take your time) "
                                    "without asking a question.",
                     "small_talk": "Greetings, audio checks, pleasantries, or the speaker thinking aloud.",
                     "incomplete": "An unfinished fragment; the speaker is clearly still mid-sentence.",
                     "other": "None of the above."}},
        "complete": {"type": "noul",
                     "instructions": "Is `transcript.latest` a complete question or statement rather than a "
                                     "sentence cut off midway?",
                     "criteria": {"true": "Complete; nothing more is needed to understand it.",
                                  "false": "Cut off; more words are clearly coming."}},
        "parent": {"type": "choice",
                   "instructions": "Which card in `cards` does `transcript.latest` build on, if any?",
                   "criteria": parent_options},
        "needs_screen": {"type": "noul",
                         "instructions": "To answer `transcript.latest` well, does one need the code or problem "
                                         "shown in `screen.text`?"},
        "screen_mode": {"type": "choice", "instructions": "What is on the user's screen, per `screen`?",
                        "criteria": {"coding": "A code editor or coding problem.",
                                     "call": "A video call or meeting window.", "other": "Anything else."}},
        "kind": {"type": "choice",
                 "instructions": "What kind of answer does `transcript.latest` call for?",
                 "criteria": {"behavioural": "A story from the user's experience.",
                              "concept": "Explaining a technical concept.",
                              "system_design": "Designing or scaling a system.",
                              "new_code": "Writing new code.",
                              "explain_screen_code": "Explaining or fixing the code on screen.",
                              "none": "No answer is needed."}},
        "multi": {"type": "noul",
                  "instructions": "Does `transcript.latest` contain two or more distinct questions?"},
    }


def top(answer):
    if answer["type"] == "noul":
        return f"{answer['noul']:.2f}"
    return f"{answer['choice']}({answer['probabilities'][answer['choice']]:.2f})"


def main() -> None:
    args = [a for a in sys.argv[1:] if not a.startswith("--")]
    repeats = int(args[0]) if args else 3
    if "--no-screen-text" in sys.argv:  # what Jev decides from app + title alone, without OCR
        for _, _, _, state in SCENARIOS:
            state["screen"] = {k: v for k, v in state["screen"].items() if k != "text"}
    headers = {"Authorization": f"Bearer {os.environ['TYPESAFE_API_KEY']}"}
    latencies = []
    correct_type = correct_parent = 0
    with httpx.Client(timeout=30, headers=headers, http2=False) as client:
        client.post(URL, json={"model": MODEL, "state": "warm up", "questions": {
            "q": {"type": "noul", "instructions": "Is `state` a greeting?"}}})
        for rep in range(repeats):
            for name, want_type, want_parent, state in SCENARIOS:
                body = {"model": MODEL, "state": state, "questions": questions(state["cards"])}
                t0 = time.perf_counter()
                r = client.post(URL, json=body)
                dt = time.perf_counter() - t0
                if r.status_code != 200:
                    print(f"{name}: HTTP {r.status_code} {r.text[:300]}")
                    return
                latencies.append(dt)
                if rep == 0:
                    a = r.json()["answers"]
                    ok_t = a["type"]["choice"] == want_type
                    ok_p = a["parent"]["choice"] == want_parent
                    correct_type += ok_t
                    correct_parent += ok_p
                    print(f"{name:32s} {dt:5.2f}s type={top(a['type'])}{'' if ok_t else ' ✗ want ' + want_type} "
                          f"parent={top(a['parent'])}{'' if ok_p else ' ✗ want ' + want_parent} "
                          f"complete={top(a['complete'])} screen={top(a['needs_screen'])} "
                          f"mode={top(a['screen_mode'])} kind={top(a['kind'])} multi={top(a['multi'])} "
                          f"in={r.json()['usage']['input_tokens']}")
    latencies.sort()
    p95 = latencies[min(len(latencies) - 1, int(len(latencies) * 0.95))]
    print(f"\nlatency over {len(latencies)} calls: p50={statistics.median(latencies):.2f}s p95={p95:.2f}s "
          f"min={latencies[0]:.2f}s max={latencies[-1]:.2f}s")
    print(f"type correct {correct_type}/{len(SCENARIOS)}, parent correct {correct_parent}/{len(SCENARIOS)}")


if __name__ == "__main__":
    main()
