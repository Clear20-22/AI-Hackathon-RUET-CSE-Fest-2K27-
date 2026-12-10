import json

from app.api_types import MISSING
from app.rules.features import FactContext
from app.rules.registry import FEATURES
from app.validation import validate
from tests.test_core import CUST, transfer, ts

SID = "S-f"


def ev(d):
    e = validate(json.dumps(d).encode())
    assert not hasattr(e, "status"), e
    return e


def login(seq, m, ok, dev="D-1", cust=CUST):
    return ev({"session_id": SID, "seq": seq, "type": "LOGIN", "ts": ts(m), "received_at": ts(m),
               "customer": cust, "device_id": dev, "geo": "Dhaka", "success": ok})


def card(seq, m, amt, card_id="K-1"):
    return ev({"session_id": SID, "seq": seq, "type": "CARD_TXN", "ts": ts(m), "received_at": ts(m),
               "customer": CUST, "account_id": "A-1", "amount": amt, "card_id": card_id,
               "merchant": {"id": "M", "category": "GROCERY", "country": "BD"}, "entry_mode": "POS"})


def ctx(cur, hist, bal=1000, fraud=()):
    return FactContext(cur, hist, bal, set(fraud))


def test_window_edges_inclusive():
    hist = [login(2, 0, False), login(3, 15, False)]
    cur = ev(transfer(SID, 4, 10, 45))
    c = ctx(cur, hist)
    assert c.get("f.failed_logins_45m") == 2  # 22:00 is exactly 45 min before
    assert c.get("f.failed_logins_30m") == 1
    assert c.get("f.mins_since_fail") == 30
    assert c.get("f.mins_since_login") is MISSING
    assert c.get("f.failed_logins_50m") is MISSING  # undefined window
    assert c.get("f.card_30m") is MISSING  # no card_id on a transfer


def test_include_current_and_max():
    hist = [card(2, 0, 50), card(3, 5, 900)]
    cur = card(4, 6, 2000)
    c = ctx(cur, hist)
    assert c.get("f.card_max_120m") == 2000  # includes current
    assert c.get("f.card_max_30m") == 900
    assert c.get("f.small_card_10m") == 1
    assert c.get("f.card_cnt_5m") == 1  # 22:05..22:06 window [22:01, 22:06]
    assert c.get("f.out_sum_30m_inc") == 2950 and c.get("f.out_sum_30m") == 950
    assert c.get("f.mins_since_out") == 1


def test_builtins_and_memo():
    t1 = transfer(SID, 2, 100, 0); t1["memo"] = "old memo"
    t2 = transfer(SID, 3, 100, 1)  # no memo -> latest is missing
    cur = transfer(SID, 4, 15000, 2, first_seen="2026-12-01"); cur["geo"] = "Rajshahi"
    c = ctx(ev(cur), [ev(t1), ev(t2)], bal=65000, fraud={"X-9"})
    assert c.get("f.last_memo") is MISSING
    assert c.get("counterparty.first_seen_days") == 9
    assert c.get("counterparty.is_new") is False
    assert c.get("counterparty.confirmed_fraud") is True
    assert c.get("txn.geo_is_home") is False
    assert c.get("txn.amount_pct_of_monthly_avg") == 50
    assert c.get("account.balance") == 65000
    assert c.get("txn.hour") == 22
    assert c.get("f.senders_to_cp_60m") == 1 and c.get("f.payers_60m") == 1
    assert c.get("event.merchant.category") is MISSING


def test_registry_complete():
    expected = {
        "f.agents_90m", "f.bills_20m", "f.card_30m", "f.card_cnt_5m", "f.card_count_10m", "f.card_max_120m",
        "f.card_max_30m", "f.card_txn_15m", "f.cash_count_60m", "f.cash_max_45m", "f.cashouts_10m",
        "f.cp_senders_30m", "f.cust_amt_60m", "f.dev_big_60m", "f.dev_fail_30m", "f.dev_people_60m",
        "f.devices_60m", "f.failed_25m", "f.last_memo", "f.last_out_memo", "f.last_reset_method",
        "f.mins_since_device_change", "f.mins_since_fail", "f.mins_since_login", "f.mins_since_out",
        "f.mins_since_reset", "f.mins_since_sim_swap", "f.new_device", "f.out_cnt_60m", "f.out_new_sum_90m",
        "f.out_sum_30m_inc", "f.payers_60m", "f.senders_15m", "f.senders_to_cp_60m", "f.small_card_10m",
        "f.tr_max_60m",
        *[f"f.failed_logins_{n}m" for n in (20, 30, 45, 60)],
        *[f"f.out_count_{n}m" for n in (10, 15, 20, 25, 30)],
        *[f"f.out_sum_{n}m" for n in (15, 30, 60, 90)],
    }
    assert set(FEATURES) == expected
