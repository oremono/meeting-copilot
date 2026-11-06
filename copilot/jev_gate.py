"""Jev (TypeSafe's decision model) as the single semantic gate.

One request per speaker final: the context packet as `state`, eight typed
questions answered in parallel, calibrated probabilities back. `decide` turns
them into one action. Measured in spikes/jev_probe.py: p50 0.32 s.
"""

import asyncio
import re
import time
from dataclasses import asdict, dataclass

import httpx

from .session_log import log_event

URL = "https://api.typesafe.ai/v1/systemone"
MODEL = "jev-1.14.0"  # pinned: thresholds below were tuned against it
PRICE_PER_INPUT_TOKEN = 0.042 / 1_000_000  # USD; output is free
MAX_PARENT_OPTIONS = 20
BREAKER_FAILURES = 3     # this many failures in a row: Jev is down, stop waiting on it ...
BREAKER_COOLDOWN = 30.0  # ... for this long (straight to the heuristics), then try it again

TYPES = {
    "new_question": "A new question or task for the user, not about any card in `cards`.",
    "continues_inflight": "Finishes or extends the question being answered in `inflight` "
                          "(the speaker paused mid-question or added a clause).",
    "followup": "A follow-up that builds on an earlier question in `cards` or on what the user said "
                "in `transcript.recent`.",
    "about_screen_code": "Asks about the code the user is writing, shown in `screen.text`.",
    "instruction": "Tells the user what to do (start coding, share screen, take your time) "
                   "without asking a question.",
    "small_talk": "Greetings, audio checks, pleasantries, or the speaker thinking aloud.",
    "incomplete": "An unfinished fragment; the speaker is clearly still mid-sentence.",
    "other": "None of the above.",
}
QUESTION_TYPES = ("new_question", "continues_inflight", "followup", "about_screen_code")
PHASES = {
    "none": "Continues the current round, task or topic.",
    "new_round": "Opens a new meeting round or a different task or problem (moving on, switching "
                 "topics, introducing a new section), not just another question on the same topic.",
    "qa": "Moves to the user's own questions for the speaker, or wraps the meeting up.",
}
# a backchannel is short, has no "?" and no question cue; the cue list is wh-words, auxiliaries and task verbs
QUESTION_CUE = re.compile(r"\b(what|why|how|when|where|which|who|whom|whose|can|could|would|should|do|does|did|"
                          r"is|are|was|were|explain|describe|tell|walk|define|write|implement|design|show|"
                          r"compare|give|list|solve)\b", re.I)
BACKCHANNEL_MAX_WORDS = 3
KINDS = {
    "behavioural": "A story from the user's experience.",
    "concept": "Explaining a technical concept.",
    "system_design": "Designing or scaling a system.",
    "new_code": "Writing new code.",
    "explain_screen_code": "Explaining or fixing the code on screen.",
    "none": "No answer is needed.",
}


@dataclass(frozen=True)
class Verdict:
    type: str
    type_p: float
    complete: float
    parent: int | None
    parent_p: float
    needs_screen: float
    mode: str
    kind: str
    multi: float
    input_tokens: int = 0
    seconds: float = 0.0
    type_probs: tuple[tuple[str, float], ...] = ()
    phase: str = "none"    # the likeliest phase change ("new_round" | "qa"), "none" when there is none
    phase_p: float = 0.0   # probability the latest line opens a new round / task / the user's questions
    confirming: float = 0.0  # probability the latest line only restates what the user said

    @property
    def question_mass(self) -> float:
        """Probability the utterance asks something of the user, across all question-like labels."""
        probs = dict(self.type_probs) or {self.type: self.type_p}
        return sum(probs.get(k, 0.0) for k in QUESTION_TYPES)


@dataclass(frozen=True)
class Thresholds:
    question: float = 0.6     # question mass needed to answer
    no_question: float = 0.35  # below this question mass, ignore; in between, fall back to the heuristics
    incomplete: float = 0.6   # `incomplete` this sure: hold the fragment for the next final
    complete: float = 0.4     # below this, hold too, unless it's clearly a question already
    parent: float = 0.6       # parent choice needed to thread a follow-up
    screen: float = 0.5       # attach the screenshot to the answer
    backchannel: float = 0.8  # a 3-word "Okay." with no cue needs this question mass to get a card
    # `phase_change` this sure: a new round, so the old context goes. Replaying the 2026-11-05 meeting's 173
    # gate packets: every real round or new task scored >= 0.5 except the dashboard scenario (0.43); the
    # false positives at 0.5 were rapid-fire topic switches, where nothing worth keeping is lost
    phase: float = 0.5
    qa_phase: float = 0.9     # entering the user's questions mutes cards, so it must be sure (small talk hit 0.47)
    qa_question: float = 0.9  # in the user's-questions phase only a clear question gets a card
    # `confirming` this sure: the line only restates the user, so no card. Two replays of the 2026-11-06
    # meeting's 200 gate packets: the highest line that might need a card scored 0.66, and a score moves up to
    # about 0.07 between runs near here. At 0.75 it stops 6 lines and loses no real question
    confirming: float = 0.75


def questions(cards: list[dict]) -> dict:
    parents = {"none": "It does not build on any card in `cards`."}
    for c in cards[-MAX_PARENT_OPTIONS:]:
        parents[f"card_{c['id']}"] = f"Builds on card {c['id']}: {c['title']} ({c['question']})"[:300]
    return {
        "type": {"type": "choice", "criteria": TYPES,
                 "instructions": "Classify the speaker's latest utterance `transcript.latest`, reading it in "
                                 "the context of `transcript.recent` (speaker and user speech), the open "
                                 "answer cards in `cards`, the answer streaming in `inflight`, and `screen`."},
        "complete": {"type": "noul",
                     "instructions": "Is `transcript.latest` a complete question or statement rather than a "
                                     "sentence cut off midway?",
                     "criteria": {"true": "Complete; nothing more is needed to understand it.",
                                  "false": "Cut off; more words are clearly coming."}},
        "parent": {"type": "choice", "criteria": parents,
                   "instructions": "Which card in `cards` does `transcript.latest` build on, if any?"},
        "needs_screen": {"type": "noul",
                         "instructions": "To answer `transcript.latest` well, does one need the code or problem "
                                         "shown in `screen.text`?"},
        "screen_mode": {"type": "choice", "instructions": "What is on the user's screen, per `screen`?",
                        "criteria": {"coding": "A code editor or coding problem.",
                                     "call": "A video call or meeting window.", "other": "Anything else."}},
        "kind": {"type": "choice", "criteria": KINDS,
                 "instructions": "What kind of answer does `transcript.latest` call for?"},
        "multi": {"type": "noul",
                  "instructions": "Does `transcript.latest` contain two or more distinct questions?"},
        "phase_change": {"type": "choice", "criteria": PHASES,
                         "instructions": "Does the speaker's latest line `transcript.latest` open a new round "
                                         "or task, or move to the user's questions?"},
        "confirming": {"type": "noul",
                       "instructions": "Is the speaker's latest line `transcript.latest` only restating what the "
                                       "user just said, to check they understood it, so that a yes is all it needs?",
                       "criteria": {"true": "A restatement or check of the user's own point; it asks nothing new, "
                                            "and it doesn't challenge or correct them.",
                                    "false": "It asks something new, adds a new fact or constraint, or challenges "
                                             "or corrects the user."}},
    }


def parse(data: dict, seconds: float) -> Verdict:
    a = data["answers"]

    def pick(key: str) -> tuple[str, float]:
        choice = a[key]["choice"]
        return choice, float(a[key]["probabilities"].get(choice, 0.0))

    typ, typ_p = pick("type")
    parent, parent_p = pick("parent")
    phase, phase_p = "none", 0.0
    if "phase_change" in a:  # absent in older replies and fixtures
        changes = {k: float(p) for k, p in a["phase_change"]["probabilities"].items() if k != "none"}
        if changes:
            phase, phase_p = max(changes, key=changes.get), min(1.0, sum(changes.values()))
    return Verdict(
        type=typ, type_p=typ_p, complete=float(a["complete"]["noul"]),
        parent=int(parent.removeprefix("card_")) if parent.startswith("card_") else None, parent_p=parent_p,
        needs_screen=float(a["needs_screen"]["noul"]), mode=a["screen_mode"]["choice"],
        kind=a["kind"]["choice"], multi=float(a["multi"]["noul"]),
        input_tokens=int(data.get("usage", {}).get("input_tokens", 0)), seconds=seconds,
        type_probs=tuple((k, float(p)) for k, p in a["type"]["probabilities"].items()),
        phase=phase, phase_p=phase_p,
        confirming=float(a["confirming"]["noul"]) if "confirming" in a else 0.0)  # absent in older replies and fixtures


def is_backchannel(text: str) -> bool:
    """"Okay.", "Yes, right.": three words or fewer, no "?" and nothing that asks."""
    return len(text.split()) <= BACKCHANNEL_MAX_WORDS and "?" not in text and not QUESTION_CUE.search(text)


def decide(v: Verdict | None, inflight_card: int | None, t: Thresholds = Thresholds(), *,
           allow_hold: bool = True, text: str | None = None) -> tuple[str, int | None]:
    """-> (action, card id). Actions: hold, ignore, combine, followup, new, fallback.

    Replays of real meetings showed `complete` is often low on a real question that
    Deepgram cut a word early, so a clear question is answered rather than held.
    `text` (the utterance) lets a backchannel through the 0.35-0.6 fallback band without a card.
    """
    if v is None:
        return "fallback", None
    mass = v.question_mass
    if allow_hold and ((v.type == "incomplete" and v.type_p >= t.incomplete)
                       or (v.complete < t.complete and mass < t.question)):
        return "hold", None
    if mass < t.no_question or v.confirming >= t.confirming:
        return "ignore", None
    if text is not None and mass < t.backchannel and is_backchannel(text):  # "Okay." made duplicate cards in the band
        return "ignore", None
    if mass < t.question:
        return "fallback", None
    probs = dict(v.type_probs) or {v.type: v.type_p}
    best = max(QUESTION_TYPES, key=lambda k: probs.get(k, 0.0))
    if best == "continues_inflight" and inflight_card is not None:
        return "combine", inflight_card
    if best != "new_question" and v.parent is not None and v.parent_p >= t.parent:
        return ("combine" if v.parent == inflight_card else "followup"), v.parent
    return "new", None


class JevGate:
    def __init__(self, api_key: str, *, model: str = MODEL, timeout: float = 1.5,
                 clock=time.monotonic) -> None:
        # 1.5 s total: calls measured 0.60-0.65 s, and at 0.8 s (per httpx phase) a slow one fell back to
        # the heuristics, which also drops the screenshot. The session log records every fallback.
        self.model = model
        self.timeout = timeout
        self._client = httpx.AsyncClient(headers={"Authorization": f"Bearer {api_key}"}, timeout=timeout)
        self.calls = 0
        self.failures = 0
        self.input_tokens = 0
        self._clock = clock
        self._in_a_row = 0          # consecutive failures
        self._open_until = 0.0      # circuit breaker: skip Jev until then

    @property
    def cost_usd(self) -> float:
        return self.input_tokens * PRICE_PER_INPUT_TOKEN

    async def warm(self) -> None:
        """Opens the TLS connection so the first real gate call doesn't pay for it."""
        try:
            await self._client.post(URL, timeout=5, json={
                "model": self.model, "state": "warm up",
                "questions": {"q": {"type": "noul", "instructions": "Is `state` a greeting?"}}})
        except httpx.HTTPError:
            pass

    async def evaluate(self, state: dict) -> Verdict | None:
        """None on timeout or error; the caller falls back to the heuristics."""
        if self._clock() < self._open_until:  # Jev is down: don't add up to `timeout` to every final
            return None
        t0 = time.perf_counter()
        try:
            r = await asyncio.wait_for(self._client.post(URL, json={
                "model": self.model, "state": state, "questions": questions(state.get("cards", []))}),
                self.timeout)
            r.raise_for_status()
            verdict = parse(r.json(), time.perf_counter() - t0)
        except Exception as exc:  # any failure means "use the heuristics", never a lost utterance
            self.failures += 1
            self._in_a_row += 1
            log_event("gate_error", error=f"{type(exc).__name__}: {exc}"[:300],
                      seconds=round(time.perf_counter() - t0, 3), packet=state)
            if self._in_a_row >= BREAKER_FAILURES:
                self._open_until = self._clock() + BREAKER_COOLDOWN
                log_event("gate_breaker", state="open", failures=self._in_a_row, cooldown_s=BREAKER_COOLDOWN)
            return None
        if self._in_a_row >= BREAKER_FAILURES:
            log_event("gate_breaker", state="closed")
        self._in_a_row = 0
        self.calls += 1
        self.input_tokens += verdict.input_tokens
        log_event("gate", seconds=round(verdict.seconds, 3), packet=state, verdict=asdict(verdict))
        return verdict

    async def close(self) -> None:
        await self._client.aclose()
