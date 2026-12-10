"""Per-night state and the sequencer (PLAN §4.3, §4.4).

One drain task per session processes events strictly in seq order. All bookkeeping
is synchronous between awaits; the only awaits are the gap wait and compiling.
"""
from __future__ import annotations

import asyncio
import logging
import os
import time
from dataclasses import dataclass, field
from typing import Optional

from app import pipeline
from app.api_types import MONEY, ApiResponse, Event, error
from app.rules.evaluator import CompiledRuleset

log = logging.getLogger("nightwatch.session")

MAX_SESSIONS = int(os.environ.get("NW_MAX_SESSIONS", "5000"))
MAX_PENDING = int(os.environ.get("NW_MAX_PENDING", "1000"))

PENDING, PROCESSING, COMPLETED, SKIPPED = "PENDING", "PROCESSING", "COMPLETED", "SKIPPED"


@dataclass
class Slot:
    event: Event
    state: str
    future: asyncio.Future
    arrived: float
    deadline: float
    response: Optional[ApiResponse] = None


class Session:
    def __init__(self, ev: Event):
        cfg = ev.raw["config"]
        self.id = ev.session_id
        self.config = cfg
        self.accounts = {
            a["account_id"]: {"customer_id": a["customer_id"], "available": a["balance"], "frozen": False}
            for a in cfg["accounts"]
        }
        self.ruleset = CompiledRuleset(None, "APPROVE", "NONE")
        self.history: list[Event] = []
        self.processed: dict[int, Event] = {}
        self.holds: dict[int, dict] = {}
        self.holds_used: dict[tuple, int] = {}
        self.fraud_payees: set[str] = set()
        self.slots: dict[int, Slot] = {}
        self.skipped: set[int] = set()
        self.next_expected = 1
        self.gap_s = cfg["gap_timeout_ms"] / 1000.0
        self._wake = asyncio.Event()
        self._drainer: Optional[asyncio.Task] = None

    # ------------------------------------------------------------------ checks
    def account_error(self, ev: Event) -> Optional[ApiResponse]:
        if ev.type in MONEY:
            if ev.raw["account_id"] not in self.accounts:
                return error(400, "UNKNOWN_ACCOUNT")
            if ev.type == "TRANSFER" and ev.raw["rail"] == "INTERNAL" and \
                    ev.raw["counterparty"]["account_id"] not in self.accounts:
                return error(400, "UNKNOWN_ACCOUNT")
        return None

    def pending_count(self) -> int:
        return sum(1 for s in self.slots.values() if s.state in (PENDING, PROCESSING))

    def active(self) -> bool:
        return self.pending_count() > 0

    # ------------------------------------------------------------------ submit
    async def submit(self, ev: Event, deadline: float) -> ApiResponse:
        slot = self.slots.get(ev.seq)
        if slot is not None:
            if slot.event.fingerprint != ev.fingerprint:
                return error(409, "PAYLOAD_MISMATCH")
            if slot.state == COMPLETED:
                return slot.response
            return await asyncio.shield(slot.future)
        if ev.seq in self.skipped or ev.seq < self.next_expected:
            return error(409, "STALE_SEQ")
        if self.pending_count() >= MAX_PENDING:
            return error(503, "BUSY")
        loop = asyncio.get_running_loop()
        slot = Slot(ev, PENDING, loop.create_future(), loop.time(), deadline)
        self.slots[ev.seq] = slot
        self._wake.set()
        if self._drainer is None or self._drainer.done():
            self._drainer = asyncio.ensure_future(self._drain())
        return await asyncio.shield(slot.future)

    # ------------------------------------------------------------------ drain
    def _settle(self, slot: Slot, resp: ApiResponse) -> None:
        slot.response = resp
        slot.state = COMPLETED
        self.next_expected = slot.event.seq + 1
        if not slot.future.done():
            slot.future.set_result(resp)

    async def _drain(self) -> None:
        loop = asyncio.get_running_loop()
        while True:
            self._wake.clear()
            slot = self.slots.get(self.next_expected)
            if slot is not None and slot.state == PENDING:
                await self._run(slot)
                continue
            pending = [s for s in self.slots.values() if s.state == PENDING and s.event.seq > self.next_expected]
            if not pending:
                return
            # Gap: next_expected is missing. PROVISIONAL (PLAN §6 Q4): one shared deadline
            # from the earliest pending arrival.
            gap_deadline = min(s.arrived for s in pending) + self.gap_s
            wait = gap_deadline - loop.time()
            if wait > 0:
                try:
                    await asyncio.wait_for(self._wake.wait(), timeout=wait)
                except asyncio.TimeoutError:
                    pass
                continue
            log.info("session %s: giving up seq %s", self.id, self.next_expected)
            self.skipped.add(self.next_expected)
            self.next_expected += 1

    async def _run(self, slot: Slot) -> None:
        ev = slot.event
        slot.state = PROCESSING
        try:
            if time.monotonic() >= slot.deadline:
                # PROVISIONAL (PLAN §6 Q9): cannot start before its deadline -> no state change.
                self._settle(slot, error(503, "TIMEOUT"))
                return
            outcome = await pipeline.process(self, ev, slot.deadline)
            resp = pipeline.commit(self, ev, outcome)
            self._settle(slot, resp)
        except Exception:
            log.exception("session %s seq %s failed", self.id, ev.seq)
            self._settle(slot, error(500, "INTERNAL"))
        finally:
            if not slot.future.done():
                self._settle(slot, error(500, "INTERNAL"))


class Registry:
    """All sessions. No state is shared between sessions."""

    def __init__(self):
        self.sessions: dict[str, Session] = {}

    def get_or_create(self, ev: Event) -> Session | ApiResponse:
        s = self.sessions.get(ev.session_id)
        if s is not None:
            return s
        if ev.type != "SESSION_START":
            return error(400, "UNKNOWN_SESSION")
        if len(self.sessions) >= MAX_SESSIONS:
            return error(503, "BUSY")
        s = Session(ev)  # created synchronously, before any await
        self.sessions[ev.session_id] = s
        return s
