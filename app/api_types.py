"""Shared types: the API response wrapper, the MISSING sentinel and the parsed event."""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from typing import Any


class _Missing:
    """A fact that is absent, null, or does not apply. Emitted as JSON null."""

    _instance = None

    def __new__(cls):
        if cls._instance is None:
            cls._instance = super().__new__(cls)
        return cls._instance

    def __repr__(self) -> str:
        return "MISSING"

    def __bool__(self) -> bool:
        return False


MISSING: Any = _Missing()


@dataclass(frozen=True)
class ApiResponse:
    status: int
    body: dict


def error(status: int, code: str) -> ApiResponse:
    return ApiResponse(status, {"error": code})


ACK_BODY = {"decision": "ACK", "reason_codes": ["NONE"], "matched_rules": [], "actions": []}


def ack() -> ApiResponse:
    return ApiResponse(200, {k: (list(v) if isinstance(v, list) else v) for k, v in ACK_BODY.items()})


MONEY_IN = frozenset({"SALARY_CREDIT", "REMITTANCE_IN"})
MONEY_OUT = frozenset({"TRANSFER", "MFS_CASHOUT", "CARD_TXN", "BILL_PAY"})
MONEY = MONEY_IN | MONEY_OUT


@dataclass
class Event:
    """A validated event. `raw` is the parsed payload exactly as received."""

    raw: dict
    session_id: str
    seq: int
    type: str
    t: int  # ts as epoch seconds
    local: datetime  # ts as a naive Dhaka wall-clock time
    fingerprint: str = field(default="", compare=False)
