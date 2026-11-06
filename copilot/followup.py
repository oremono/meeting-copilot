"""Cheap follow-up cue: does a question lean on the one before it?

No model call. The model confirms with @@CONT / @@NEW; this only decides
routing. Thresholds are heuristics to tune from session logs.
"""

import re

_LEADING = (
    "and", "also", "so", "but", "then", "why", "what about", "how about",
    "what if", "okay and", "ok and", "and then", "follow up", "following up",
    "building on that", "going back to",
)
_REFERENCE = re.compile(
    r"\b(it|that|this|those|these|them|same|instead|there|then|either|both|the previous|the last one|"
    r"you mentioned|you said|your answer|that approach|that design|that solution)\b",
    re.IGNORECASE,
)
_STANDALONE = re.compile(
    r"\b(tell me about|walk me through|describe a time|give me an example|introduce yourself|"
    r"why do you want|what are your|where do you see)\b"
    # task openers: the "that" in "write a function that..." is a relative pronoun, not a reference
    r"|^(write|implement|design|build|create|code up|explain|describe|define|compare|given)\b",
    re.IGNORECASE,
)


def _normalise(text: str) -> str:
    return " ".join(re.sub(r"[^\w\s']", " ", text.lower()).split())


def is_followup_fragment(text: str) -> bool:
    words = _normalise(text)
    if not words:
        return False
    if _STANDALONE.search(words):
        return False
    if any(words == cue or words.startswith(cue + " ") for cue in _LEADING):
        return True
    # short questions that lean on a reference ("how does that scale?") are follow-ups;
    # long ones that merely contain "it" usually stand alone
    return len(words.split()) <= 12 and bool(_REFERENCE.search(words))
