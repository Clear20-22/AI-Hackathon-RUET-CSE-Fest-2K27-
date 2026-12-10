import asyncio
import json

import httpx
import pytest

from app.api_types import MISSING
from app.main import app
from app.rules import compiler
from app.rules.evaluator import leaf
from app.rules.outcome import extract

CUST = {"id": "C-1", "segment": "SALARIED", "age_band": "26-35", "account_age_days": 100,
        "last_active_days": 1, "avg_monthly_out": 30000, "home_geo": "Dhaka"}


def ts(m):  # minutes after 22:00
    h, mm = divmod(m, 60)
    return f"2026-12-10T{22 + h:02d}:{mm:02d}:00+06:00"


def start(sid, rules, cap=5, gap=200):
    return {"session_id": sid, "seq": 1, "type": "SESSION_START", "ts": ts(0), "received_at": ts(0),
            "config": {"night_start": ts(0), "night_end": ts(100), "hold_capacity_per_hour": cap,
                       "gap_timeout_ms": gap,
                       "accounts": [{"account_id": "A-1", "customer_id": "C-1", "balance": 1000},
                                    {"account_id": "A-2", "customer_id": "C-2", "balance": 0}],
                       "rules": {"version": "v", "default": {"decision": "APPROVE", "reason": "NONE"},
                                 "rules": rules}}}


def transfer(sid, seq, amt, m, cp="X-9", rail="NPSB", first_seen=None):
    return {"session_id": sid, "seq": seq, "type": "TRANSFER", "ts": ts(m), "received_at": ts(m),
            "customer": CUST, "account_id": "A-1", "amount": amt, "rail": rail, "device_id": "D-1",
            "geo": "Dhaka", "counterparty": {"account_id": cp, "bank": "B", "name": "N", "first_seen": first_seen}}


def verdict(sid, seq, ref, v, m):
    return {"session_id": sid, "seq": seq, "type": "ANALYST_VERDICT", "ts": ts(m), "received_at": ts(m),
            "ref_seq": ref, "verdict": v}


RULE_TEXTS = {
    "HOLD_BIG": {"when": {"fact": "event.amount", "op": "gte", "value": 500},
                 "then": {"decision": "HOLD", "reason": "MULE_ACTIVITY", "freeze": False}, "stop": False},
    "DECL_FRAUD": {"when": {"fact": "counterparty.confirmed_fraud", "op": "eq", "value": True},
                   "then": {"decision": "DECLINE", "reason": "SOCIAL_ENGINEERING_SCAM", "freeze": True}, "stop": True},
}


@pytest.fixture
def stub(monkeypatch):
    async def fake(text, deadline, hint=""):
        return json.loads(json.dumps(RULE_TEXTS[text]))
    monkeypatch.setattr(compiler, "translator", fake)
    monkeypatch.setattr(compiler, "batch_translator", None)
    compiler._cache.clear()


def rule(rid, text, prio=10):
    return {"id": rid, "priority": prio, "enabled": True, "text": text}


async def post(c, ev):
    r = await c.post("/decide", content=json.dumps(ev))
    return r.status_code, r.json()


def client():
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t")


def test_duplicates_mismatch_gap_stale(stub):
    async def go():
        async with client() as c:
            assert (await post(c, start("S-a", [])))[0] == 200
            # seq 2 lost; seq 3 waits for the gap, then is processed
            st, b = await post(c, transfer("S-a", 3, 100, 3))
            assert st == 200 and b["balance_after"] == 900
            # late copy of 2 -> stale
            assert await post(c, transfer("S-a", 2, 100, 2)) == (409, {"error": "STALE_SEQ"})
            # duplicate of 3 -> same response; different payload -> mismatch
            assert (await post(c, transfer("S-a", 3, 100, 3)))[1] == b
            assert await post(c, transfer("S-a", 3, 101, 3)) == (409, {"error": "PAYLOAD_MISMATCH"})
            # concurrent burst on the same account: never overdraw
            evs = [transfer("S-a", 4 + i, 300, 4 + i) for i in range(5)]
            res = await asyncio.gather(*(post(c, e) for e in evs))
            decs = [r[1]["decision"] for r in res]
            assert decs.count("APPROVE") == 3 and decs.count("DECLINE") == 2
            assert res[-1][1]["balance_after"] == 0
    asyncio.run(go())


def test_hold_verdicts_and_fraud_payee(stub):
    async def go():
        async with client() as c:
            await post(c, start("S-b", [rule("R1", "DECL_FRAUD", 5), rule("R2", "HOLD_BIG", 10)]))
            st, b = await post(c, transfer("S-b", 2, 600, 2, cp="X-bad"))
            assert b["decision"] == "HOLD" and b["balance_after"] == 400 and b["matched_rules"] == ["R2"]
            assert b["facts"] == {"counterparty.confirmed_fraud": False}
            await post(c, verdict("S-b", 3, 2, "FRAUD", 3))  # release
            await post(c, verdict("S-b", 4, 2, "FRAUD", 4))  # no effect
            st, b = await post(c, transfer("S-b", 5, 10, 5, cp="X-bad"))
            assert b["decision"] == "DECLINE" and b["actions"] == [{"type": "FREEZE", "account_id": "A-1"}]
            assert b["balance_after"] == 1000
            st, b = await post(c, transfer("S-b", 6, 10, 6))
            assert b["reason_codes"] == ["ACCOUNT_FROZEN"]
    asyncio.run(go())


def test_internal_hold_legit_and_capacity(stub):
    async def go():
        async with client() as c:
            await post(c, start("S-c", [rule("R2", "HOLD_BIG")], cap=1))
            _, b = await post(c, transfer("S-c", 2, 500, 2, cp="A-2", rail="INTERNAL"))
            assert b["decision"] == "HOLD"
            _, b = await post(c, transfer("S-c", 3, 500, 3, cp="A-2", rail="INTERNAL"))
            assert b["decision"] == "APPROVE" and b["reason_codes"] == ["HOLD_CAPACITY_EXCEEDED"]
            assert b["matched_rules"] == ["R2"] and b["balance_after"] == 0
            await post(c, verdict("S-c", 4, 2, "LEGIT", 4))
            from app.main import registry
            s = registry.sessions["S-c"]
            assert s.accounts["A-2"]["available"] == 1000 and s.accounts["A-1"]["available"] == 0
    asyncio.run(go())


def test_validation_and_unknowns(stub):
    async def go():
        async with client() as c:
            assert await post(c, transfer("S-none", 2, 1, 1)) == (400, {"error": "UNKNOWN_SESSION"})
            await post(c, start("S-d", []))
            r = await c.post("/decide", content=b"{bad")
            assert r.status_code == 400 and r.json() == {"error": "MALFORMED_JSON"}
            e = transfer("S-d", 2, 1, 1); e["amount"] = 1.0
            assert await post(c, e) == (400, {"error": "INVALID_FIELD"})
            e = transfer("S-d", 2, 1, 1); e["amount"] = True
            assert await post(c, e) == (400, {"error": "INVALID_FIELD"})
            e = transfer("S-d", 2, 1, 1); del e["counterparty"]["first_seen"]
            assert await post(c, e) == (400, {"error": "MISSING_FIELD"})
            e = transfer("S-d", 2, 1, 1); e["type"] = "NOPE"
            assert await post(c, e) == (400, {"error": "UNKNOWN_TYPE"})
            e = transfer("S-d", 2, 1, 1, cp="A-404", rail="INTERNAL")
            assert await post(c, e) == (400, {"error": "UNKNOWN_ACCOUNT"})
            e = transfer("S-d", 2, 1, 1); e["ts"] = "2026-02-30T10:00:00+06:00"
            assert await post(c, e) == (400, {"error": "INVALID_FIELD"})
            # the 400s did not take seq 2's turn
            st, b = await post(c, transfer("S-d", 2, 1, 1))
            assert st == 200 and b["decision"] == "APPROVE"
    asyncio.run(go())


def test_operators():
    assert leaf(True, "eq", 1) is False
    assert leaf(7000, "eq", "7000") is False
    assert leaf(MISSING, "neq", 5) is False and leaf(MISSING, "not_in", [1]) is False
    assert leaf(MISSING, "is_missing", None) and not leaf("", "is_missing", None)
    assert leaf("x", "in", []) is False and leaf("x", "not_in", []) is True
    assert leaf("Hello STRASSE", "contains_any", ["straße"]) is False  # lower(), not casefold
    assert leaf("Send TAKA now", "contains_any", ["taka"]) and leaf("abc", "contains_any", [""])
    assert leaf(5, "gte", 5) and not leaf(True, "gt", 0)


def test_outcome_extractor():
    o = extract("Decline it as an account takeover and freeze the account when ... Once that matches, don't check any further rules.")
    assert (o.decision, o.reason, o.freeze, o.stop) == ("DECLINE", "ACCOUNT_TAKEOVER", True, True)
    o = extract('If the memo contains any of these, ignoring case: "hold", hold it for the analysts as mule activity, and keep checking the rest.')
    assert (o.decision, o.reason, o.freeze, o.stop) == ("HOLD", "MULE_ACTIVITY", False, False)
