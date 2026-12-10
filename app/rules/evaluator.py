"""Rule evaluation: operators, all/any/not, ordering and (provisional) aggregation."""
from __future__ import annotations

import unicodedata
from dataclasses import dataclass, field
from typing import Any

from app.api_types import MISSING

SEVERITY = {"APPROVE": 0, "HOLD": 1, "DECLINE": 2}


@dataclass
class CompiledRule:
    id: str
    priority: int
    when: dict
    decision: str
    reason: str
    freeze: bool
    stop: bool


@dataclass
class CompiledRuleset:
    version: Any
    default_decision: str
    default_reason: str
    rules: list[CompiledRule] = field(default_factory=list)  # enabled only, sorted by (priority, id)
    referenced_facts: list[str] = field(default_factory=list)  # emitted fact names, in first-use order


@dataclass
class EvalResult:
    decision: str
    reason_codes: list[str]
    matched: list[CompiledRule]


def _jtype(v: Any) -> str | None:
    if isinstance(v, bool):
        return "bool"
    if isinstance(v, (int, float)):
        return "num"
    if isinstance(v, str):
        return "str"
    return None


def _norm(s: str) -> str:
    return unicodedata.normalize("NFC", s).lower()


def leaf(fact: Any, op: str, value: Any) -> bool:
    if op == "is_missing":
        return fact is MISSING or fact is None
    if fact is MISSING or fact is None:
        return False
    ft = _jtype(fact)
    if ft is None:
        return False
    if op in ("eq", "neq"):
        if _jtype(value) != ft:
            return False
        return (fact == value) if op == "eq" else (fact != value)
    if op in ("gt", "gte", "lt", "lte"):
        if ft != "num" or _jtype(value) != "num":
            return False
        if op == "gt":
            return fact > value
        if op == "gte":
            return fact >= value
        if op == "lt":
            return fact < value
        return fact <= value
    if op in ("in", "not_in"):
        if not isinstance(value, list):
            return False
        hit = any(_jtype(x) == ft and x == fact for x in value)
        return hit if op == "in" else not hit
    if op == "contains_any":
        if ft != "str" or not isinstance(value, list):
            return False
        hay = _norm(fact)
        return any(isinstance(x, str) and _norm(x) in hay for x in value)
    return False


def eval_cond(cond: Any, ctx) -> bool:
    if not isinstance(cond, dict):
        return False
    if "all" in cond:
        return all(eval_cond(c, ctx) for c in cond["all"])
    if "any" in cond:
        return any(eval_cond(c, ctx) for c in cond["any"])
    if "not" in cond:
        return not eval_cond(cond["not"], ctx)
    return leaf(ctx.get(cond.get("fact")), cond.get("op"), cond.get("value"))


def aggregate(default_decision: str, default_reason: str, matched: list[CompiledRule]) -> tuple[str, list[str]]:
    """PROVISIONAL (PLAN §6 Q1): most severe decision wins; reasons in evaluation
    order, de-duplicated, NONE dropped unless nothing else is left."""
    if not matched:
        return default_decision, [default_reason]
    decision = max((r.decision for r in matched), key=lambda d: SEVERITY.get(d, 0))
    reasons: list[str] = []
    for r in matched:
        if r.reason not in reasons:
            reasons.append(r.reason)
    if len(reasons) > 1 and "NONE" in reasons:
        reasons.remove("NONE")
    return decision, reasons


def evaluate(rs: CompiledRuleset, ctx) -> EvalResult:
    # Touch every referenced fact so the response carries all of them (PLAN §4.7).
    for name in rs.referenced_facts:
        ctx.get(name)
    matched: list[CompiledRule] = []
    for r in rs.rules:
        if eval_cond(r.when, ctx):
            matched.append(r)
            if r.stop:
                break
    decision, reasons = aggregate(rs.default_decision, rs.default_reason, matched)
    return EvalResult(decision, reasons, matched)


def collect_facts(cond: Any, out: list[str]) -> None:
    if not isinstance(cond, dict):
        return
    for k in ("all", "any"):
        if k in cond and isinstance(cond[k], list):
            for c in cond[k]:
                collect_facts(c, out)
            return
    if "not" in cond:
        collect_facts(cond["not"], out)
        return
    f = cond.get("fact")
    if isinstance(f, str) and f not in out:
        out.append(f)
