"""Fact lookup for one event: event.* paths, built-in facts and features.

Values are memoized per event and never cached across events.
"""
from __future__ import annotations

from datetime import date
from typing import Any, Iterable, Sequence

from app.api_types import MISSING, MONEY_OUT, Event
from app.rules.registry import BUILTINS, EVENT_FIELDS, FEATURES, Feature


def field(ev: Event, path: str) -> Any:
    """Typed field access: a path counts only if the event's type carries it (PS §7.3)."""
    spec = EVENT_FIELDS.get(path)
    if spec is None or ev.type not in spec[0]:
        return MISSING
    cur: Any = ev.raw
    for part in path.split("."):
        if not isinstance(cur, dict) or part not in cur:
            return MISSING
        cur = cur[part]
    return MISSING if cur is None else cur


def _jkey(v: Any) -> tuple:
    """Distinct-value key where values of different JSON types differ."""
    if isinstance(v, bool):
        return ("b", v)
    if isinstance(v, (int, float)):
        return ("n", v)
    if isinstance(v, str):
        return ("s", v)
    return ("o", repr(v))


def _is_int(v: Any) -> bool:
    return isinstance(v, int) and not isinstance(v, bool)


class FactContext:
    def __init__(self, event: Event, history: Sequence[Event], balance_before: int | None,
                 fraud_payees: Iterable[str]):
        self.ev = event
        self.history = history
        self.balance_before = balance_before
        self.fraud_payees = fraud_payees
        self._memo: dict[str, Any] = {}

    def get(self, name: str) -> Any:
        if name in self._memo:
            return self._memo[name]
        try:
            v = self._compute(name)
        except Exception:  # a fact lookup never raises
            v = MISSING
        self._memo[name] = v
        return v

    # ------------------------------------------------------------------
    def _compute(self, name: str) -> Any:
        if not isinstance(name, str):
            return MISSING
        if name.startswith("event."):
            return field(self.ev, name[6:])
        if name in BUILTINS:
            return self._builtin(name)
        feat = FEATURES.get(name)
        if feat is not None:
            return self._feature(feat)
        return MISSING

    def _builtin(self, name: str) -> Any:
        ev = self.ev
        if ev.type not in MONEY_OUT:
            return MISSING
        if name == "account.balance":
            return MISSING if self.balance_before is None else self.balance_before
        if name == "txn.hour":
            return ev.local.hour
        if name == "txn.geo_is_home":
            geo, home = field(ev, "geo"), field(ev, "customer.home_geo")
            if geo is MISSING or home is MISSING:
                return MISSING
            return geo == home
        if name == "txn.amount_pct_of_monthly_avg":
            amt, avg = field(ev, "amount"), field(ev, "customer.avg_monthly_out")
            if not _is_int(amt) or not _is_int(avg):
                return MISSING
            return (amt * 100) // max(1, avg)
        if ev.type != "TRANSFER":
            return MISSING
        cp = ev.raw.get("counterparty")
        if not isinstance(cp, dict):
            return MISSING
        if name == "counterparty.is_new":
            return cp.get("first_seen") is None
        if name == "counterparty.first_seen_days":
            fs = cp.get("first_seen")
            if fs is None:
                return MISSING
            return (ev.local.date() - date.fromisoformat(fs)).days
        if name == "counterparty.confirmed_fraud":
            return cp.get("account_id") in self.fraud_payees
        if name == "counterparty.mins_since_beneficiary_add":
            cust, payee = field(ev, "customer.id"), cp.get("account_id")
            if cust is MISSING or payee is None:
                return MISSING
            for past in reversed(self.history):
                if (past.type == "BENEFICIARY_ADD" and field(past, "customer.id") == cust
                        and field(past, "beneficiary.account_id") == payee):
                    return (ev.t - past.t) // 60
            return MISSING
        return MISSING

    def _qualifies(self, f: Feature, past: Event, key_val: Any) -> bool:
        if past.type not in f.types:
            return False
        pk = field(past, f.key)
        if pk is MISSING or _jkey(pk) != _jkey(key_val):
            return False
        if f.window is not None and not (self.ev.t - f.window * 60 <= past.t <= self.ev.t):
            return False
        if f.filter is not None and not f.filter(_flat(past)):
            return False
        return True

    def _feature(self, f: Feature) -> Any:
        ev = self.ev
        key_val = field(ev, f.key)
        if key_val is MISSING:
            return MISSING
        matches = [p for p in self.history if self._qualifies(f, p, key_val)]
        if f.include_current and self._qualifies(f, ev, key_val):
            matches.append(ev)

        agg = f.agg
        if agg == "count":
            return len(matches)
        if agg.startswith("distinct:"):
            p = agg.split(":", 1)[1]
            vals = {_jkey(v) for v in (field(m, p) for m in matches) if v is not MISSING}
            return len(vals)
        if agg.startswith("sum:"):
            return sum(v for v in (field(m, "amount") for m in matches) if _is_int(v))
        if agg.startswith("max:"):
            vals = [v for v in (field(m, "amount") for m in matches) if _is_int(v)]
            return max(vals) if vals else MISSING
        if agg.startswith("latest:"):
            if not matches:
                return MISSING
            return field(matches[-1], agg.split(":", 1)[1])
        if agg == "mins_since":
            if not matches:
                return MISSING
            return (ev.t - matches[-1].t) // 60
        return MISSING


def _flat(ev: Event) -> dict:
    """Filter view of an event: only the fields its type carries."""
    out = {}
    for p in ("amount", "success"):
        v = field(ev, p)
        if v is not MISSING:
            out[p] = v
    if ev.type == "TRANSFER":
        cp = ev.raw.get("counterparty")
        out["counterparty"] = cp if isinstance(cp, dict) else {}
    return out
