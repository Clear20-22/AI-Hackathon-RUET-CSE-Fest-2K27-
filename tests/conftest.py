"""Test fixtures. The stub translator stands in for Claude in offline tests only;
it maps the Night 0 texts to the ASTs published in RL §1.7."""
import json
import pathlib

import pytest

from app.rules import compiler

ROOT = pathlib.Path(__file__).resolve().parents[1]
NIGHT0 = ROOT / "problem_set" / "Night_Watch_Night_0.json"

ATO02 = {"when": {"all": [
    {"fact": "f.mins_since_sim_swap", "op": "lte", "value": 60},
    {"fact": "counterparty.is_new", "op": "eq", "value": True},
    {"any": [{"fact": "event.amount", "op": "gte", "value": 50000},
             {"fact": "f.out_count_10m", "op": "gte", "value": 1}]}]},
    "then": {"decision": "DECLINE", "reason": "ACCOUNT_TAKEOVER", "freeze": True}, "stop": True}
ATO03 = {"when": {"all": [
    {"fact": "f.failed_logins_45m", "op": "gte", "value": 2},
    {"fact": "f.mins_since_sim_swap", "op": "lte", "value": 60}]},
    "then": {"decision": "HOLD", "reason": "ACCOUNT_TAKEOVER", "freeze": False}, "stop": False}


def night0_texts():
    d = json.loads(NIGHT0.read_text())
    out = {}
    for dl in d["deliveries"]:
        ev = dl["event"]
        rs = ev.get("config", {}).get("rules") if ev["type"] == "SESSION_START" else ev.get("rules")
        if rs:
            for r in rs["rules"]:
                out[r["text"]] = ATO03 if r["id"] == "R-ATO-03" else ATO02
    return out


@pytest.fixture
def stub_translator(monkeypatch):
    table = dict(night0_texts())
    calls = []

    async def fake(text, deadline, hint=""):
        calls.append(text)
        if text in table:
            return json.loads(json.dumps(table[text]))
        raise compiler.CompileFailed("unknown text in stub")

    monkeypatch.setattr(compiler, "translator", fake)
    monkeypatch.setattr(compiler, "batch_translator", None)
    compiler._cache.clear()
    fake.table = table
    fake.calls = calls
    return fake
