import asyncio
import json
import time

import pytest

from app.rules import compiler
from tests.test_core import CUST, client, post, rule, start, transfer, ts

AST = {
    "HOLD_BIG": ({"fact": "event.amount", "op": "gte", "value": 500}, "HOLD", "MULE_ACTIVITY", False, False),
    "DECL_BIG": ({"fact": "event.amount", "op": "gte", "value": 800}, "DECLINE", "ACCOUNT_TAKEOVER", True, False),
    "APPROVE_ALL": ({"all": []}, "APPROVE", "NONE", False, False),
    "HOLD_STOP": ({"fact": "event.amount", "op": "gte", "value": 1}, "HOLD", "CARD_TESTING", False, True),
    "LATE_FACT": ({"fact": "f.out_count_10m", "op": "gte", "value": 99}, "DECLINE", "MULE_ACTIVITY", False, False),
    "SAME_REASON": ({"fact": "event.amount", "op": "gte", "value": 1}, "HOLD", "MULE_ACTIVITY", False, False),
}


@pytest.fixture
def stub(monkeypatch):
    calls = []

    async def fake(text, deadline, hint=""):
        calls.append(text)
        if text.startswith("SLOW"):
            await asyncio.sleep(0.3)
            text = text[4:]
        if text == "BROKEN" or text not in AST:
            raise compiler.CompileFailed("stub cannot compile")
        when, d, r, fr, st = AST[text]
        return {"when": json.loads(json.dumps(when)), "then": {"decision": d, "reason": r, "freeze": fr}, "stop": st}

    monkeypatch.setattr(compiler, "translator", fake)
    monkeypatch.setattr(compiler, "batch_translator", None)
    compiler._cache.clear()
    return calls


def rules_update(sid, seq, rules, m, default=("APPROVE", "NONE")):
    return {"session_id": sid, "seq": seq, "type": "RULES_UPDATE", "ts": ts(m), "received_at": ts(m),
            "rules": {"version": "u", "default": {"decision": default[0], "reason": default[1]}, "rules": rules}}


def credit(sid, seq, amt, m):
    return {"session_id": sid, "seq": seq, "type": "SALARY_CREDIT", "ts": ts(m), "received_at": ts(m),
            "customer": CUST, "account_id": "A-1", "amount": amt, "source": "ACME"}


def run(coro):
    return asyncio.run(coro)


def test_duplicate_while_compiling_shares_one_compile(stub):
    async def go():
        async with client() as c:
            await post(c, start("T-1", []))
            u = rules_update("T-1", 2, [rule("R", "SLOWHOLD_STOP")], 2)
            a, b = await asyncio.gather(post(c, u), post(c, u))
            assert a == b == (200, {"decision": "ACK", "reason_codes": ["NONE"], "matched_rules": [], "actions": []})
            assert stub.count("SLOWHOLD_STOP") == 1
    run(go())


def test_failed_rules_update_keeps_old_rules_and_duplicate_gets_422(stub):
    async def go():
        async with client() as c:
            await post(c, start("T-2", [rule("R", "HOLD_BIG")]))
            bad = rules_update("T-2", 2, [rule("R", "APPROVE_ALL"), rule("X", "BROKEN", 20)], 2,
                               default=("DECLINE", "NONE"))
            assert await post(c, bad) == (422, {"error": "COMPILATION_FAILED"})
            assert await post(c, bad) == (422, {"error": "COMPILATION_FAILED"})
            _, b = await post(c, transfer("T-2", 3, 600, 3))
            assert b["decision"] == "HOLD" and b["matched_rules"] == ["R"]
    run(go())


def test_failed_session_start_uses_default(stub):
    async def go():
        async with client() as c:
            s = start("T-3", [rule("X", "BROKEN")])
            s["config"]["rules"]["default"] = {"decision": "HOLD", "reason": "NONE"}
            assert await post(c, s) == (422, {"error": "COMPILATION_FAILED"})
            _, b = await post(c, transfer("T-3", 2, 10, 2))
            assert b["decision"] == "HOLD" and b["reason_codes"] == ["NONE"] and b["matched_rules"] == []
            assert b["facts"] == {} and b["balance_after"] == 990
    run(go())


def test_multi_match_aggregation_and_freeze(stub):
    async def go():
        async with client() as c:
            await post(c, start("T-4", [rule("A", "APPROVE_ALL", 1), rule("B", "HOLD_BIG", 2),
                                        rule("C", "DECL_BIG", 3), rule("D", "SAME_REASON", 4)]))
            _, b = await post(c, transfer("T-4", 2, 900, 2))
            assert b["matched_rules"] == ["A", "B", "C", "D"]
            assert b["decision"] == "DECLINE"
            assert b["reason_codes"] == ["MULE_ACTIVITY", "ACCOUNT_TAKEOVER"]
            assert b["actions"] == [{"type": "FREEZE", "account_id": "A-1"}] and b["balance_after"] == 1000
            # money in still credits a frozen account
            _, b = await post(c, credit("T-4", 3, 50, 3))
            assert b["decision"] == "APPROVE" and b["balance_after"] == 1050 and "facts" not in b
    run(go())


def test_stop_still_reports_facts_of_later_rules(stub):
    async def go():
        async with client() as c:
            await post(c, start("T-5", [rule("S", "HOLD_STOP", 1), rule("L", "LATE_FACT", 2)]))
            _, b = await post(c, transfer("T-5", 2, 1000, 2))  # exactly the balance: passes funds check
            assert b["matched_rules"] == ["S"] and b["decision"] == "HOLD" and b["balance_after"] == 0
            assert b["facts"] == {"f.out_count_10m": 0}
    run(go())


def test_consecutive_losses_do_not_stack(stub):
    async def go():
        async with client() as c:
            await post(c, start("T-6", [], gap=300))
            t0 = time.monotonic()
            st, b = await post(c, transfer("T-6", 5, 10, 5))  # seqs 2, 3, 4 lost
            took = time.monotonic() - t0
            assert st == 200 and took < 0.6, took
            for s in (2, 3, 4):
                assert (await post(c, transfer("T-6", s, 10, s)))[0] == 409
    run(go())


def test_sessions_are_isolated(stub):
    async def go():
        async with client() as c:
            await post(c, start("T-7a", []))
            await post(c, start("T-7b", []))
            await post(c, transfer("T-7a", 2, 700, 2))
            _, b = await post(c, transfer("T-7b", 2, 700, 2))
            assert b["balance_after"] == 300
            # same seq, different session: not a mismatch
            _, b = await post(c, transfer("T-7a", 3, 300, 3))
            assert b["balance_after"] == 0
    run(go())
