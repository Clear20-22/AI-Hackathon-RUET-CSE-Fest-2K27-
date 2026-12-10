"""Deterministic outcome extractor (RL §1.7 outcome words).

Quoted literals are removed first so a memo word like "hold" cannot be mistaken
for an outcome. Each part is authoritative only when exactly one candidate is found.
"""
from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Optional

_QUOTED = re.compile(r'"[^"]*"|“[^”]*”')
_DECISION = {
    "APPROVE": re.compile(r"\bapprov(?:e|es|ed|ing)\b"),
    # "hold" only as the outcome verb ("hold it", "put it on hold", "for the analysts"),
    # never a condition verb like "both of these hold:".
    "HOLD": re.compile(r"\bhold(?:s|ing)?\s+(?:it|this|the|them)\b|\bon\s+hold\b|\bheld\s+for\b|\bfor\s+(?:the\s+)?analysts?\b"),
    "DECLINE": re.compile(r"\bdeclin(?:e|es|ed|ing)\b"),
}
_REASON = {
    "ACCOUNT_TAKEOVER": re.compile(r"\baccount[\s-]+takeovers?\b"),
    "MULE_ACTIVITY": re.compile(r"\bmule[\s-]+activit(?:y|ies)\b"),
    "SOCIAL_ENGINEERING_SCAM": re.compile(r"\bsocial[\s-]+engineering[\s-]+scams?\b"),
    "CARD_TESTING": re.compile(r"\bcard[\s-]+testing\b"),
    "DORMANT_REACTIVATION": re.compile(r"\bdormant[\s-]+reactivations?\b"),
    "NONE": re.compile(r"\bno[\s-]+fraud[\s-]+reasons?\b"),
}
_FREEZE = re.compile(r"\bfreez(?:e|es|ing)\b|\bfrozen\b")
_STOP = re.compile(r"\b(?:don't|do not|dont|doesn't|does not)\s+check\s+any\s+(?:further|more|other)\b|\bno\s+further\s+rules?\b")
_CONTINUE = re.compile(r"\bkeep(?:s|ing)?\s+checking\b|\bcontinue\s+checking\b")


@dataclass
class Outcome:
    decision: Optional[str]
    reason: Optional[str]
    freeze: Optional[bool]
    stop: Optional[bool]


def _clean(text: str) -> str:
    t = text.replace("’", "'").replace("‘", "'")
    t = _QUOTED.sub(" ", t)
    return t.lower()


def extract(text: str) -> Outcome:
    t = _clean(text)
    decisions = [d for d, rx in _DECISION.items() if rx.search(t)]
    reasons = [r for r, rx in _REASON.items() if rx.search(t)]
    stop_hit, cont_hit = bool(_STOP.search(t)), bool(_CONTINUE.search(t))
    decision = decisions[0] if len(decisions) == 1 else None
    reason = reasons[0] if len(reasons) == 1 else None
    stop = True if (stop_hit and not cont_hit) else False if (cont_hit and not stop_hit) else None
    freeze: Optional[bool]
    if decision is None:
        freeze = None
    else:
        freeze = decision == "DECLINE" and bool(_FREEZE.search(t))
    return Outcome(decision, reason, freeze, stop)
