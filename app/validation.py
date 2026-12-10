"""Stateless request validation (PS §7, §8.4). Returns an Event or a 400 ApiResponse."""
from __future__ import annotations

import json
import re
from datetime import date, datetime, timedelta, timezone
from typing import Any

from app.api_types import ApiResponse, Event, error

TS_RE = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}\+06:00$")
DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
DHAKA = timezone(timedelta(hours=6))

SEGMENTS = {"STUDENT", "SALARIED", "BUSINESS", "ELDERLY", "EXPAT_FAMILY", "GENERAL"}
AGE_BANDS = {"18-25", "26-35", "36-45", "46-59", "60+"}
RAILS = {"NPSB", "BEFTN", "RTGS", "INTERNAL"}
ENTRY_MODES = {"ONLINE", "POS"}
VERDICTS = {"FRAUD", "LEGIT"}
TYPES = {
    "ANALYST_VERDICT", "BENEFICIARY_ADD", "BILL_PAY", "CARD_TXN", "DEVICE_CHANGE", "LOGIN", "MFS_CASHOUT",
    "PASSWORD_RESET", "REMITTANCE_IN", "RULES_UPDATE", "SALARY_CREDIT", "SESSION_END", "SESSION_START",
    "SIM_SWAP", "TRANSFER",
}


class Invalid(Exception):
    def __init__(self, code: str):
        self.code = code


def _reject_constant(name: str):
    raise ValueError(name)


def parse_body(raw: bytes) -> Any:
    try:
        return json.loads(raw, parse_constant=_reject_constant)
    except (ValueError, RecursionError, UnicodeDecodeError):
        raise Invalid("MALFORMED_JSON")


# ---------------------------------------------------------------- field checkers
def _get(obj: dict, key: str) -> Any:
    if key not in obj or obj[key] is None:
        raise Invalid("MISSING_FIELD")
    return obj[key]


def _str(obj: dict, key: str) -> str:
    v = _get(obj, key)
    if not isinstance(v, str):
        raise Invalid("INVALID_FIELD")
    return v


def _int(obj: dict, key: str, minimum: int | None = None) -> int:
    v = _get(obj, key)
    if not isinstance(v, int) or isinstance(v, bool):
        raise Invalid("INVALID_FIELD")
    if minimum is not None and v < minimum:
        raise Invalid("INVALID_FIELD")
    return v


def _bool(obj: dict, key: str) -> bool:
    v = _get(obj, key)
    if not isinstance(v, bool):
        raise Invalid("INVALID_FIELD")
    return v


def _enum(obj: dict, key: str, allowed: set) -> str:
    v = _get(obj, key)
    if not isinstance(v, str) or v not in allowed:
        raise Invalid("INVALID_FIELD")
    return v


def _obj(obj: dict, key: str) -> dict:
    v = _get(obj, key)
    if not isinstance(v, dict):
        raise Invalid("INVALID_FIELD")
    return v


def _ts(obj: dict, key: str) -> datetime:
    v = _str(obj, key)
    if not TS_RE.match(v):
        raise Invalid("INVALID_FIELD")
    try:
        return datetime.fromisoformat(v)
    except ValueError:
        raise Invalid("INVALID_FIELD")


def _opt_str(obj: dict, key: str) -> None:
    if key in obj and obj[key] is not None and not isinstance(obj[key], str):
        raise Invalid("INVALID_FIELD")


def _customer(ev: dict) -> None:
    c = _obj(ev, "customer")
    _str(c, "id")
    _enum(c, "segment", SEGMENTS)
    _enum(c, "age_band", AGE_BANDS)
    _int(c, "account_age_days", 0)
    _int(c, "last_active_days", 0)
    _int(c, "avg_monthly_out", 0)
    _str(c, "home_geo")


def _money(ev: dict) -> None:
    _customer(ev)
    _str(ev, "account_id")
    _int(ev, "amount", 1)


def _ruleset(rs: Any) -> None:
    """Rulesets are always well-formed (RL §1.1); check only what we rely on."""
    if not isinstance(rs, dict):
        raise Invalid("INVALID_FIELD")
    d = _obj(rs, "default")
    _str(d, "decision")
    _str(d, "reason")
    rules = _get(rs, "rules")
    if not isinstance(rules, list):
        raise Invalid("INVALID_FIELD")
    for r in rules:
        if not isinstance(r, dict):
            raise Invalid("INVALID_FIELD")
        _str(r, "id")
        _int(r, "priority")
        _bool(r, "enabled")
        _str(r, "text")


def _by_type(t: str, ev: dict) -> None:
    if t == "ANALYST_VERDICT":
        _int(ev, "ref_seq")
        _enum(ev, "verdict", VERDICTS)
    elif t == "BENEFICIARY_ADD":
        _customer(ev)
        b = _obj(ev, "beneficiary")
        for k in ("account_id", "bank", "name"):
            _str(b, k)
    elif t == "BILL_PAY":
        _money(ev)
        _str(ev, "biller_category")
    elif t == "CARD_TXN":
        _money(ev)
        _str(ev, "card_id")
        m = _obj(ev, "merchant")
        for k in ("id", "category", "country"):
            _str(m, k)
        _enum(ev, "entry_mode", ENTRY_MODES)
    elif t == "DEVICE_CHANGE":
        _customer(ev)
        _str(ev, "old_device_id")
        _str(ev, "new_device_id")
    elif t == "LOGIN":
        _customer(ev)
        _str(ev, "device_id")
        _str(ev, "geo")
        _bool(ev, "success")
    elif t == "MFS_CASHOUT":
        _money(ev)
        _str(ev, "agent_id")
        _str(ev, "geo")
        _opt_str(ev, "memo")
    elif t == "PASSWORD_RESET":
        _customer(ev)
        _str(ev, "device_id")
        _str(ev, "method")
    elif t == "REMITTANCE_IN":
        _money(ev)
        _str(ev, "source_country")
    elif t == "RULES_UPDATE":
        _ruleset(_get(ev, "rules"))
    elif t == "SALARY_CREDIT":
        _money(ev)
        _str(ev, "source")
    elif t == "SESSION_START":
        cfg = _obj(ev, "config")
        _ts(cfg, "night_start")
        _ts(cfg, "night_end")
        _int(cfg, "hold_capacity_per_hour", 0)
        _int(cfg, "gap_timeout_ms", 0)
        accts = _get(cfg, "accounts")
        if not isinstance(accts, list):
            raise Invalid("INVALID_FIELD")
        for a in accts:
            if not isinstance(a, dict):
                raise Invalid("INVALID_FIELD")
            _str(a, "account_id")
            _str(a, "customer_id")
            _int(a, "balance", 0)
        _ruleset(_get(cfg, "rules"))
    elif t == "SIM_SWAP":
        _customer(ev)
    elif t == "TRANSFER":
        _money(ev)
        _enum(ev, "rail", RAILS)
        _str(ev, "device_id")
        _str(ev, "geo")
        cp = _obj(ev, "counterparty")
        for k in ("account_id", "bank", "name"):
            _str(cp, k)
        if "first_seen" not in cp:
            raise Invalid("MISSING_FIELD")
        fs = cp["first_seen"]
        if fs is not None:
            if not isinstance(fs, str) or not DATE_RE.match(fs):
                raise Invalid("INVALID_FIELD")
            try:
                date.fromisoformat(fs)
            except ValueError:
                raise Invalid("INVALID_FIELD")
        _opt_str(ev, "memo")
    # SESSION_END: envelope only


def validate(raw: bytes) -> Event | ApiResponse:
    try:
        ev = parse_body(raw)
        if not isinstance(ev, dict):
            raise Invalid("MALFORMED_JSON")
        session_id = _str(ev, "session_id")
        seq = _int(ev, "seq", 1)
        t = _get(ev, "type")
        if not isinstance(t, str) or t not in TYPES:
            raise Invalid("UNKNOWN_TYPE")
        ts = _ts(ev, "ts")
        _ts(ev, "received_at")
        _by_type(t, ev)
    except Invalid as e:
        return error(400, e.code)
    local = ts.astimezone(DHAKA).replace(tzinfo=None)
    return Event(raw=ev, session_id=session_id, seq=seq, type=t, t=int(ts.timestamp()), local=local,
                 fingerprint=fingerprint(ev))


def fingerprint(ev: dict) -> str:
    """PROVISIONAL (PLAN §6 Q2): the full payload, canonical JSON."""
    return json.dumps(ev, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
