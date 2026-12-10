"""Replay a night file against a base URL and diff every graded field.

Usage:  python -m tools.replay <night.json> [--url http://127.0.0.1:8000] [--keep-session]

* Sends only the `event` object, never the expected body.
* Deliveries are sent in file order. Consecutive deliveries of an "ooo" wave with the
  same block are fired concurrently, in file order, with a small stagger.
* By default the session_id is replaced by a fresh one so repeated runs do not collide.
"""
from __future__ import annotations

import argparse
import asyncio
import json
import sys
import time
import uuid
from typing import Any

import httpx

GRADED = ("decision", "reason_codes", "matched_rules", "actions", "balance_after")
MONEY = {"TRANSFER", "MFS_CASHOUT", "CARD_TXN", "BILL_PAY", "SALARY_CREDIT", "REMITTANCE_IN"}


def compare(expected_status: int, expected: dict, status: int, body: Any, ev_type: str) -> list[str]:
    diffs = []
    if status != expected_status:
        diffs.append(f"status {status} != {expected_status}")
    if not isinstance(body, dict):
        return diffs + ["body is not an object"]
    if "error" in expected:
        if body.get("error") != expected["error"]:
            diffs.append(f"error {body.get('error')!r} != {expected['error']!r}")
        return diffs
    for k in GRADED:
        exp = expected.get(k)
        got = body.get(k)
        if k == "balance_after" and exp is None and got is None:
            continue
        if json.dumps(exp) != json.dumps(got):
            diffs.append(f"{k}: {json.dumps(got)} != {json.dumps(exp)}")
    for fk, fv in (expected.get("facts") or {}).items():
        got = (body.get("facts") or {}).get(fk, "<absent>")
        if json.dumps(got) != json.dumps(fv):
            diffs.append(f"facts[{fk}]: {json.dumps(got)} != {json.dumps(fv)}")
    if ev_type in MONEY and not (isinstance(body.get("explanation"), str) and body["explanation"]):
        diffs.append("explanation missing")
    return diffs


async def run(path: str, url: str, keep_session: bool, client: httpx.AsyncClient | None = None) -> int:
    night = json.load(open(path))
    sid_map: dict[str, str] = {}

    def prep(ev: dict) -> dict:
        ev = dict(ev)
        if not keep_session:
            sid = ev.get("session_id")
            if isinstance(sid, str):
                ev["session_id"] = sid_map.setdefault(sid, f"{sid}-{uuid.uuid4().hex[:8]}")
        return ev

    own = client is None
    client = client or httpx.AsyncClient(base_url=url, timeout=10.0)
    failures = 0
    max_lat = 0.0

    async def send(d: dict, delay: float):
        nonlocal max_lat
        await asyncio.sleep(delay)
        t0 = time.monotonic()
        r = await client.post("/decide", content=json.dumps(prep(d["event"])).encode(),
                              headers={"content-type": "application/json"})
        lat = time.monotonic() - t0
        max_lat = max(max_lat, lat)
        try:
            body = r.json()
        except Exception:
            body = None
        return d, r.status_code, body, lat

    groups: list[list[dict]] = []
    for d in night["deliveries"]:
        if d.get("wave") == "ooo" and groups and groups[-1][0].get("wave") == "ooo" \
                and groups[-1][0].get("block") == d.get("block"):
            groups[-1].append(d)
        else:
            groups.append([d])

    waves = night.get("waves") or []
    for g in groups:
        b = g[0].get("block")
        if g[0].get("wave") == "ooo" and isinstance(b, int) and b < len(waves):
            order = waves[b].get("order") or []
            g.sort(key=lambda d: order.index(d["event"].get("seq")) if d["event"].get("seq") in order else 99)

    try:
        for g in groups:
            results = await asyncio.gather(*(send(d, i * 0.05) for i, d in enumerate(g)))
            for d, status, body, lat in results:
                ev = d["event"]
                diffs = compare(d["status"], d["body"], status, body, ev.get("type"))
                tag = "OK  " if not diffs else "FAIL"
                print(f"{tag} seq={ev.get('seq')} {ev.get('type')} {status} {lat*1000:.0f}ms")
                for x in diffs:
                    print(f"       {x}")
                if diffs:
                    print(f"       got: {json.dumps(body, ensure_ascii=False)}")
                failures += bool(diffs)
    finally:
        if own:
            await client.aclose()
    print(f"\n{len(night['deliveries']) - failures}/{len(night['deliveries'])} deliveries match; max latency {max_lat*1000:.0f}ms")
    return failures


def main() -> None:
    p = argparse.ArgumentParser()
    p.add_argument("night")
    p.add_argument("--url", default="http://127.0.0.1:8000")
    p.add_argument("--keep-session", action="store_true")
    a = p.parse_args()
    sys.exit(1 if asyncio.run(run(a.night, a.url, a.keep_session)) else 0)


if __name__ == "__main__":
    main()
