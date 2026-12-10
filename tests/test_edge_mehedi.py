"""Edge-case tests by Mehedi (Reviewer) covering PLAN §5 traps and Code_Review.md findings."""
import asyncio
import json
import sys
import time
import types

import pytest

from app.api_types import MISSING
from app.rules import compiler
from app.rules.evaluator import CompiledRule, CompiledRuleset, evaluate
from app.rules.features import FactContext
from app.session import Registry
from app.validation import validate
from tests.test_core import CUST, rule, start, transfer, ts, verdict
from tests.test_traps import rules_update

ASTS = {
    "APPROVE_ALL": {"when": {"all": []}, "then": {"decision": "APPROVE", "reason": "NONE", "freeze": False}, "stop": False},
    "HOLD_BIG": {"when": {"fact": "event.amount", "op": "gte", "value": 500},
                 "then": {"decision": "HOLD", "reason": "MULE_ACTIVITY", "freeze": False}, "stop": False},
    "DECL_BIG": {"when": {"fact": "event.amount", "op": "gte", "value": 500},
                 "then": {"decision": "DECLINE", "reason": "ACCOUNT_TAKEOVER", "freeze": True}, "stop": True},
    "DECL_BIG_NOFREEZE": {"when": {"fact": "event.amount", "op": "gte", "value": 500},
                          "then": {"decision": "DECLINE", "reason": "ACCOUNT_TAKEOVER", "freeze": False}, "stop": True},
    "DECL_FRAUD": {"when": {"fact": "counterparty.confirmed_fraud", "op": "eq", "value": True},
                   "then": {"decision": "DECLINE", "reason": "SOCIAL_ENGINEERING_SCAM", "freeze": False}, "stop": True},
    "MISMATCH_TYPES": {
        "when": {"any": [
            {"fact": "counterparty.is_new", "op": "eq", "value": 1},
            {"fact": "event.amount", "op": "eq", "value": "7000"},
        ]},
        "then": {"decision": "DECLINE", "reason": "MULE_ACTIVITY", "freeze": False}, "stop": False,
    },
    "MISSING_NOT": {
        "when": {"all": [
            {"not": {"fact": "undefined.risk_score", "op": "neq", "value": 80}},
            {"not": {"fact": "f.failed_logins_50m", "op": "not_in", "value": [1, 2]}},
        ]},
        "then": {"decision": "HOLD", "reason": "ACCOUNT_TAKEOVER", "freeze": False}, "stop": False,
    },
}


@pytest.fixture
def stub(monkeypatch):
    async def fake(text, deadline, hint=""):
        if text == "BROKEN" or text not in ASTS:
            raise compiler.CompileFailed("stub cannot compile")
        return json.loads(json.dumps(ASTS[text]))

    monkeypatch.setattr(compiler, "translator", fake)
    monkeypatch.setattr(compiler, "batch_translator", None)
    compiler._cache.clear()


async def _send(reg: Registry, raw: dict):
    ev = validate(json.dumps(raw).encode())
    if hasattr(ev, "status"):
        return ev
    s = reg.get_or_create(ev)
    if hasattr(s, "status"):
        return s
    err = s.account_error(ev)
    if err is not None:
        return err
    return await s.submit(ev, time.monotonic() + 5.0)


def test_duplicate_after_rules_update_keeps_first_response(stub):
    async def go():
        reg = Registry()
        assert (await _send(reg, start("M-1", [rule("R1", "APPROVE_ALL")]))).status == 200
        t2 = transfer("M-1", 2, 600, 2)
        first = await _send(reg, t2)
        assert first.status == 200 and first.body["decision"] == "APPROVE"
        assert (await _send(reg, rules_update("M-1", 3, [rule("R2", "DECL_BIG")], 3))).status == 200
        dup = await _send(reg, t2)
        assert dup == first
    asyncio.run(go())


def test_failed_422_takes_seq_turn_so_different_payload_gets_409(stub):
    async def go():
        reg = Registry()
        assert (await _send(reg, start("M-2", [rule("R1", "APPROVE_ALL")]))).status == 200
        bad = rules_update("M-2", 2, [rule("X", "BROKEN")], 2)
        r1 = await _send(reg, bad)
        assert r1.status == 422 and r1.body == {"error": "COMPILATION_FAILED"}
        different = rules_update("M-2", 2, [rule("R2", "HOLD_BIG")], 2)
        r2 = await _send(reg, different)
        assert r2.status == 409 and r2.body == {"error": "PAYLOAD_MISMATCH"}
    asyncio.run(go())


def test_internal_transfer_credits_frozen_target_account(stub):
    async def go():
        reg = Registry()
        s0 = start("M-3", [rule("R1", "DECL_BIG")])
        s0["config"]["accounts"] = [
            {"account_id": "A-1", "customer_id": "C-1", "balance": 1000},
            {"account_id": "A-2", "customer_id": "C-2", "balance": 1000},
        ]
        assert (await _send(reg, s0)).status == 200
        # Freeze A-2 by triggering DECL_BIG on A-2
        t_freeze = transfer("M-3", 2, 600, 2)
        t_freeze["account_id"] = "A-2"
        r_freeze = await _send(reg, t_freeze)
        assert r_freeze.body["decision"] == "DECLINE" and r_freeze.body["actions"] == [{"type": "FREEZE", "account_id": "A-2"}]
        # Approve an INTERNAL transfer from A-1 (< 500) into frozen A-2
        t_in = transfer("M-3", 3, 200, 3, cp="A-2", rail="INTERNAL")
        r_in = await _send(reg, t_in)
        assert r_in.body["decision"] == "APPROVE" and r_in.body["balance_after"] == 800
        assert reg.sessions["M-3"].accounts["A-2"]["available"] == 1200
    asyncio.run(go())


def test_hold_capacity_resets_across_hour_boundary(stub):
    async def go():
        reg = Registry()
        s0 = start("M-4", [rule("R1", "HOLD_BIG")], cap=1)
        s0["config"]["accounts"][0]["balance"] = 2000
        assert (await _send(reg, s0)).status == 200
        r1 = await _send(reg, transfer("M-4", 2, 500, 10))  # 22:10
        assert r1.body["decision"] == "HOLD"
        r2 = await _send(reg, transfer("M-4", 3, 500, 20))  # 22:20 -> capacity exceeded
        assert r2.body["decision"] == "APPROVE" and r2.body["reason_codes"] == ["HOLD_CAPACITY_EXCEEDED"]
        r3 = await _send(reg, transfer("M-4", 4, 500, 65))  # 23:05 -> new Dhaka hour bucket
        assert r3.body["decision"] == "HOLD"
    asyncio.run(go())


def test_fraud_verdict_on_declined_transfer_marks_payee(stub):
    async def go():
        reg = Registry()
        assert (await _send(reg, start("M-5", [rule("R1", "DECL_FRAUD", 1), rule("R2", "DECL_BIG_NOFREEZE", 2)]))).status == 200
        r_decl = await _send(reg, transfer("M-5", 2, 600, 2, cp="X-bad"))
        assert r_decl.body["decision"] == "DECLINE" and r_decl.body["matched_rules"] == ["R2"]
        assert (await _send(reg, verdict("M-5", 3, 2, "FRAUD", 3))).status == 200
        r_next = await _send(reg, transfer("M-5", 4, 10, 4, cp="X-bad"))
        assert r_next.body["decision"] == "DECLINE" and r_next.body["matched_rules"] == ["R1"]
    asyncio.run(go())


def test_mismatched_types_and_missing_not_compile_and_evaluate(stub):
    async def go():
        rs = await compiler.compile_ruleset({
            "version": "v",
            "default": {"decision": "APPROVE", "reason": "NONE"},
            "rules": [
                {"id": "R-MIS", "priority": 1, "enabled": True, "text": "MISMATCH_TYPES"},
                {"id": "R-NOT", "priority": 2, "enabled": True, "text": "MISSING_NOT"},
            ],
        }, time.monotonic() + 5.0)
        assert [r.id for r in rs.rules] == ["R-MIS", "R-NOT"]
        assert rs.referenced_facts == ["counterparty.is_new"]
        ev = validate(json.dumps(transfer("M-6", 2, 7000, 2)).encode())
        res = evaluate(rs, FactContext(ev, [], 10000, set()))
        assert [r.id for r in res.matched] == ["R-NOT"]
        assert res.decision == "HOLD"
    asyncio.run(go())


def test_stray_merchant_on_transfer_is_still_missing():
    raw = transfer("M-7", 2, 100, 2)
    raw["merchant"] = {"id": "M-1", "category": "GROCERY", "country": "BD"}
    ev = validate(json.dumps(raw).encode())
    ctx = FactContext(ev, [], 1000, set())
    assert ctx.get("event.merchant.category") is MISSING


@pytest.mark.xfail(reason="bug: R-M5 reasoning_effort for openai/gpt-oss is nested under provider == gemini")
def test_groq_gpt_oss_receives_reasoning_effort(monkeypatch):
    sent = {}

    class FakeResp:
        status_code = 200
        headers = {}

        def json(self):
            return {"choices": [{"finish_reason": "stop", "message": {"content": '{"ok": 1}'}}]}

    class FakeAsyncClient:
        async def post(self, url, json, timeout, headers):
            sent["payload"] = json
            return FakeResp()

    fake_httpx = types.SimpleNamespace(
        AsyncClient=FakeAsyncClient,
        TimeoutException=TimeoutError,
        HTTPError=Exception,
    )
    monkeypatch.setitem(sys.modules, "httpx", fake_httpx)
    monkeypatch.setattr(compiler, "_http", None)
    monkeypatch.setenv("GROQ_API_KEY", "dummy")
    asyncio.run(compiler._call_openai_compat("groq", "openai/gpt-oss-120b", "sys", "usr", 1.0))
    assert sent["payload"].get("reasoning_effort") == compiler.REASONING
