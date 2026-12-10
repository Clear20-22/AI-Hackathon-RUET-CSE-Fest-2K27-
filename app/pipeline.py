"""Money pipeline (PS §10.2), verdicts, and compute-then-commit.

`process()` builds an Outcome without touching session state.
`commit()` is the only place where state changes.
"""
from __future__ import annotations

import json
import logging
import time
from dataclasses import dataclass, field
from typing import Any, Callable, Optional

from app.api_types import MISSING, MONEY_IN, MONEY_OUT, ApiResponse, Event, ack, error
from app.rules import compiler
from app.rules.evaluator import CompiledRuleset, evaluate
from app.rules.features import FactContext

log = logging.getLogger("nightwatch.pipeline")


@dataclass
class Outcome:
    response: ApiResponse
    in_history: bool = True
    # state changes, applied only by commit()
    balance_deltas: dict[str, int] = field(default_factory=dict)
    freeze: Optional[str] = None
    open_hold: Optional[dict] = None  # {account_id, amount, internal_target}
    use_capacity: Optional[tuple] = None
    close_hold: Optional[int] = None
    fraud_payee: Optional[str] = None
    new_ruleset: Optional[CompiledRuleset] = None
    stored_decision: Optional[str] = None


def _fmt(v: Any) -> str:
    if v is MISSING or v is None:
        return "null"
    return json.dumps(v, ensure_ascii=False)


def _money_body(decision: str, reasons: list[str], matched: list[str], actions: list, balance: int,
                explanation: str, facts: Optional[dict] = None) -> dict:
    body = {
        "decision": decision,
        "reason_codes": reasons,
        "matched_rules": matched,
        "actions": actions,
        "balance_after": balance,
    }
    if facts is not None:
        body["facts"] = facts
    body["explanation"] = explanation
    return body


async def process(s, ev: Event, deadline: float) -> Outcome:
    t = ev.type
    if t in ("SESSION_START", "RULES_UPDATE"):
        rs = ev.raw["config"]["rules"] if t == "SESSION_START" else ev.raw["rules"]
        try:
            compiled = await compiler.compile_ruleset(rs, deadline)
        except Exception as e:  # CompileFailed, timeout, anything: keep old rules
            log.warning("seq %s %s compile failed: %s", ev.seq, t, e)
            o = Outcome(error(422, "COMPILATION_FAILED"))
            if t == "SESSION_START":
                o.new_ruleset = compiler.default_only(rs)
            return o
        return Outcome(ack(), new_ruleset=compiled)

    if t == "ANALYST_VERDICT":
        return _verdict(s, ev)

    if t in MONEY_IN:
        acct = ev.raw["account_id"]
        amt = ev.raw["amount"]
        bal = s.accounts[acct]["available"] + amt
        label = "salary credit" if t == "SALARY_CREDIT" else "incoming remittance"
        body = _money_body("APPROVE", ["NONE"], [], [], bal, f"APPROVE: money in ({label}) credited.")
        return Outcome(ApiResponse(200, body), balance_deltas={acct: amt}, stored_decision="APPROVE")

    if t in MONEY_OUT:
        return _money_out(s, ev)

    return Outcome(ack())


def _money_out(s, ev: Event) -> Outcome:
    acct = ev.raw["account_id"]
    amt = ev.raw["amount"]
    a = s.accounts[acct]
    avail = a["available"]
    if a["frozen"]:
        body = _money_body("DECLINE", ["ACCOUNT_FROZEN"], [], [], avail, "DECLINE: account frozen.")
        return Outcome(ApiResponse(200, body), stored_decision="DECLINE")
    if avail < amt:
        body = _money_body("DECLINE", ["INSUFFICIENT_FUNDS"], [], [], avail,
                           f"DECLINE: insufficient funds (available {avail} < amount {amt}).")
        return Outcome(ApiResponse(200, body), stored_decision="DECLINE")

    rs: CompiledRuleset = s.ruleset
    ctx = FactContext(ev, s.history, avail, s.fraud_payees)
    res = evaluate(rs, ctx)
    facts = {name: (None if ctx.get(name) is MISSING else ctx.get(name)) for name in rs.referenced_facts}
    matched_ids = [r.id for r in res.matched]
    decision, reasons = res.decision, list(res.reason_codes)
    o = Outcome(ApiResponse(200, {}))

    note = ""
    if decision == "HOLD":
        bucket = (ev.local.date().isoformat(), ev.local.hour)
        if s.holds_used.get(bucket, 0) >= s.config["hold_capacity_per_hour"]:
            decision, reasons = "APPROVE", ["HOLD_CAPACITY_EXCEEDED"]
            note = " Hold capacity for this hour is used up, so it is approved."
        else:
            o.use_capacity = bucket

    actions = []
    if decision == "DECLINE" and any(r.decision == "DECLINE" and r.freeze for r in res.matched):
        actions = [{"type": "FREEZE", "account_id": acct}]
        o.freeze = acct

    internal_target = ev.raw["counterparty"]["account_id"] if (
        ev.type == "TRANSFER" and ev.raw.get("rail") == "INTERNAL") else None
    if decision == "APPROVE":
        o.balance_deltas[acct] = -amt
        if internal_target is not None:
            o.balance_deltas[internal_target] = o.balance_deltas.get(internal_target, 0) + amt
    elif decision == "HOLD":
        o.balance_deltas[acct] = -amt
        o.open_hold = {"account_id": acct, "amount": amt, "internal_target": internal_target}
    balance_after = avail + o.balance_deltas.get(acct, 0)

    if res.matched:
        head = f"{res.decision} by {', '.join(f'{r.id} ({r.reason})' for r in res.matched)}"
    else:
        head = f"{res.decision} by default ({rs.default_reason}); no rule matched"
    fact_txt = ", ".join(f"{k}={_fmt(v)}" for k, v in facts.items())
    explanation = f"{head}; facts: {fact_txt}.{note}" if fact_txt else f"{head}.{note}"
    if decision == "DECLINE" and actions:
        explanation += " Account frozen."

    o.response = ApiResponse(200, _money_body(decision, reasons, matched_ids, actions, balance_after, explanation, facts))
    o.stored_decision = decision
    return o


def _verdict(s, ev: Event) -> Outcome:
    ref = ev.raw["ref_seq"]
    verdict = ev.raw["verdict"]
    o = Outcome(ack())
    hold = s.holds.get(ref)
    if hold is not None and hold["open"]:
        if verdict == "FRAUD":
            o.balance_deltas[hold["account_id"]] = hold["amount"]
        elif hold["internal_target"] is not None:
            o.balance_deltas[hold["internal_target"]] = hold["amount"]
        o.close_hold = ref
    past = s.processed.get(ref)
    if verdict == "FRAUD" and past is not None and past.type == "TRANSFER":
        o.fraud_payee = past.raw["counterparty"]["account_id"]
    return o


def commit(s, ev: Event, o: Outcome) -> ApiResponse:
    """Apply every state change of one event in one synchronous step."""
    for acct, d in o.balance_deltas.items():
        s.accounts[acct]["available"] += d
    if o.freeze:
        s.accounts[o.freeze]["frozen"] = True
    if o.use_capacity is not None:
        s.holds_used[o.use_capacity] = s.holds_used.get(o.use_capacity, 0) + 1
    if o.open_hold is not None:
        s.holds[ev.seq] = {**o.open_hold, "open": True}
    if o.close_hold is not None:
        s.holds[o.close_hold]["open"] = False
    if o.fraud_payee is not None:
        s.fraud_payees.add(o.fraud_payee)
    if o.new_ruleset is not None:
        s.ruleset = o.new_ruleset
    if o.in_history:
        s.history.append(ev)
        s.processed[ev.seq] = ev
    return o.response
