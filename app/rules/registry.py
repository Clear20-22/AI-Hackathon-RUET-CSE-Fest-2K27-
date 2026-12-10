"""The keyword table (Rule Language §2) as data.

This is the single source of truth for:
  * which event.* paths exist, and for which event types;
  * the built-in facts;
  * every feature, with its computation spec;
  * the meanings rendered into the compiler prompt.
"""
from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Callable, Optional

OUT4 = frozenset({"TRANSFER", "MFS_CASHOUT", "CARD_TXN", "BILL_PAY"})
MONEY_TYPES = frozenset({"TRANSFER", "MFS_CASHOUT", "CARD_TXN", "BILL_PAY", "SALARY_CREDIT", "REMITTANCE_IN"})
WITH_CUSTOMER = frozenset({
    "BENEFICIARY_ADD", "BILL_PAY", "CARD_TXN", "DEVICE_CHANGE", "LOGIN", "MFS_CASHOUT",
    "PASSWORD_RESET", "REMITTANCE_IN", "SALARY_CREDIT", "SIM_SWAP", "TRANSFER",
})
ALL_TYPES = frozenset({
    "ANALYST_VERDICT", "BENEFICIARY_ADD", "BILL_PAY", "CARD_TXN", "DEVICE_CHANGE", "LOGIN",
    "MFS_CASHOUT", "PASSWORD_RESET", "REMITTANCE_IN", "RULES_UPDATE", "SALARY_CREDIT",
    "SESSION_END", "SESSION_START", "SIM_SWAP", "TRANSFER",
})

# event.<path> keyword -> (event types that carry it, meaning)
EVENT_FIELDS: dict[str, tuple[frozenset, str]] = {
    "type": (ALL_TYPES, "The event type, one of the event types."),
    "amount": (MONEY_TYPES, "The amount in whole Taka (money events)."),
    "account_id": (MONEY_TYPES, "The customer's own account at the bank (money events)."),
    "customer.id": (WITH_CUSTOMER, "The customer."),
    "customer.segment": (WITH_CUSTOMER, "The customer's segment: STUDENT, SALARIED, BUSINESS, ELDERLY, EXPAT_FAMILY or GENERAL."),
    "customer.age_band": (WITH_CUSTOMER, "The customer's age band: 18-25, 26-35, 36-45, 46-59 or 60+."),
    "customer.account_age_days": (WITH_CUSTOMER, "Days since the customer's account was opened."),
    "customer.last_active_days": (WITH_CUSTOMER, "Days since the customer was last active before tonight."),
    "customer.avg_monthly_out": (WITH_CUSTOMER, "The customer's average monthly outgoing amount in Taka."),
    "customer.home_geo": (WITH_CUSTOMER, "The customer's usual city or district."),
    "geo": (frozenset({"TRANSFER", "MFS_CASHOUT", "LOGIN"}), "Where this event was made (transfer, MFS cash-out, login)."),
    "device_id": (frozenset({"TRANSFER", "LOGIN", "PASSWORD_RESET"}), "The device used (transfer, login, password reset)."),
    "rail": (frozenset({"TRANSFER"}), "The transfer rail: NPSB, BEFTN, RTGS or INTERNAL."),
    "memo": (frozenset({"TRANSFER", "MFS_CASHOUT"}), "Free text the customer wrote on a transfer or MFS cash-out; may be absent or null."),
    "counterparty.account_id": (frozenset({"TRANSFER"}), "The payee's account (transfer)."),
    "counterparty.bank": (frozenset({"TRANSFER"}), "The payee's bank (transfer)."),
    "counterparty.name": (frozenset({"TRANSFER"}), "The payee's name (transfer)."),
    "counterparty.first_seen": (frozenset({"TRANSFER"}), "The date this customer first paid this payee, or null if never (transfer)."),
    "agent_id": (frozenset({"MFS_CASHOUT"}), "The MFS agent who paid the cash out."),
    "card_id": (frozenset({"CARD_TXN"}), "The card used (card payment)."),
    "merchant.id": (frozenset({"CARD_TXN"}), "The merchant (card payment)."),
    "merchant.category": (frozenset({"CARD_TXN"}), "What the merchant sells, e.g. GROCERY (card payment)."),
    "merchant.country": (frozenset({"CARD_TXN"}), "The merchant's country, e.g. BD (card payment)."),
    "entry_mode": (frozenset({"CARD_TXN"}), "How the card was used: ONLINE or POS."),
    "biller_category": (frozenset({"BILL_PAY"}), "What kind of bill, e.g. ELECTRICITY (bill payment)."),
    "source": (frozenset({"SALARY_CREDIT"}), "Who paid the salary (salary credit)."),
    "source_country": (frozenset({"REMITTANCE_IN"}), "Where the remittance came from (incoming remittance)."),
    "success": (frozenset({"LOGIN"}), "Whether the login worked (login)."),
    "old_device_id": (frozenset({"DEVICE_CHANGE"}), "The device before the change (device change)."),
    "new_device_id": (frozenset({"DEVICE_CHANGE"}), "The device after the change (device change)."),
    "method": (frozenset({"PASSWORD_RESET"}), "How the password was reset, e.g. SMS_OTP or CALL_CENTER (password reset)."),
    "beneficiary.account_id": (frozenset({"BENEFICIARY_ADD"}), "The account saved as a payee (beneficiary add)."),
    "beneficiary.bank": (frozenset({"BENEFICIARY_ADD"}), "The saved payee's bank (beneficiary add)."),
    "beneficiary.name": (frozenset({"BENEFICIARY_ADD"}), "The saved payee's name (beneficiary add)."),
    "ref_seq": (frozenset({"ANALYST_VERDICT"}), "The seq of the earlier event the verdict is about (analyst verdict)."),
    "verdict": (frozenset({"ANALYST_VERDICT"}), "FRAUD or LEGIT (analyst verdict)."),
}

BUILTINS: dict[str, str] = {
    "account.balance": "What the customer could still spend from account_id just before this event. Money-out events only.",
    "txn.hour": "The hour a clock in Dhaka showed when the event happened, 0-23. Money-out events only.",
    "txn.geo_is_home": "Whether geo is exactly customer.home_geo. Money-out events that carry a geo; missing on the others.",
    "txn.amount_pct_of_monthly_avg": "floor(amount x 100 / max(1, avg_monthly_out)). Money-out events only.",
    "counterparty.is_new": "Whether this is a transfer to a payee this customer has never paid before: first_seen is null. Transfers only; missing on every other event.",
    "counterparty.first_seen_days": "How many days ago, counted on a calendar in Dhaka, the customer first paid this payee. Missing if first_seen is null. Transfers only.",
    "counterparty.confirmed_fraud": "Whether the bank's analysts have confirmed this payee as a fraudster (a FRAUD verdict on an earlier transfer to it). Transfers only.",
    "counterparty.mins_since_beneficiary_add": "Full minutes that had passed, when this event happened, since this customer last added this payee as a beneficiary (beneficiary.account_id equal to counterparty.account_id). Missing if never. Transfers only.",
}


@dataclass(frozen=True)
class Feature:
    name: str
    types: frozenset
    key: str  # event path shared with the current event
    agg: str  # count | distinct:<path> | sum:amount | max:amount | latest:<path> | mins_since
    window: Optional[int] = None  # minutes, inclusive; None = whole history
    include_current: bool = False
    filter: Optional[Callable[[dict], bool]] = None
    filter_text: str = ""

    @property
    def empty_is_zero(self) -> bool:
        return self.agg == "count" or self.agg.startswith("distinct:") or self.agg.startswith("sum:")


def _success_is(v: bool):
    return lambda e: type(e.get("success")) is bool and e.get("success") is v


def _amount_gte(n: int):
    return lambda e: _is_int(e.get("amount")) and e["amount"] >= n


def _amount_lte(n: int):
    return lambda e: _is_int(e.get("amount")) and e["amount"] <= n


def _first_seen_missing(e: dict) -> bool:
    cp = e.get("counterparty")
    return not isinstance(cp, dict) or cp.get("first_seen") is None


def _is_int(v) -> bool:
    return isinstance(v, int) and not isinstance(v, bool)


TR = frozenset({"TRANSFER"})
MFS = frozenset({"MFS_CASHOUT"})
CARD = frozenset({"CARD_TXN"})
LOGIN = frozenset({"LOGIN"})

_F: list[Feature] = [
    Feature("f.agents_90m", MFS, "account_id", "distinct:agent_id", 90, True),
    Feature("f.bills_20m", frozenset({"BILL_PAY"}), "account_id", "count", 20),
    Feature("f.card_30m", CARD, "card_id", "count", 30),
    Feature("f.card_cnt_5m", CARD, "card_id", "count", 5),
    Feature("f.card_count_10m", CARD, "card_id", "count", 10),
    Feature("f.card_max_120m", CARD, "card_id", "max:amount", 120, True),
    Feature("f.card_max_30m", CARD, "card_id", "max:amount", 30),
    Feature("f.card_txn_15m", CARD, "card_id", "count", 15),
    Feature("f.cash_count_60m", MFS, "customer.id", "count", 60),
    Feature("f.cash_max_45m", MFS, "account_id", "max:amount", 45),
    Feature("f.cashouts_10m", MFS, "account_id", "count", 10),
    Feature("f.cp_senders_30m", TR, "counterparty.account_id", "distinct:account_id", 30, True),
    Feature("f.cust_amt_60m", frozenset({"TRANSFER", "LOGIN"}), "customer.id", "sum:amount", 60),
    Feature("f.dev_big_60m", frozenset({"TRANSFER", "MFS_CASHOUT"}), "device_id", "count", 60,
            filter=_amount_gte(10000), filter_text="whose event.amount is at least 10000"),
    Feature("f.dev_fail_30m", LOGIN, "device_id", "count", 30,
            filter=_success_is(False), filter_text="whose event.success equals false"),
    Feature("f.dev_people_60m", frozenset({"LOGIN", "TRANSFER"}), "device_id", "distinct:customer.id", 60),
    Feature("f.devices_60m", LOGIN, "customer.id", "distinct:device_id", 60),
    Feature("f.failed_25m", LOGIN, "customer.id", "count", 25,
            filter=_success_is(False), filter_text="whose event.success equals false"),
    *[Feature(f"f.failed_logins_{n}m", LOGIN, "customer.id", "count", n,
              filter=_success_is(False), filter_text="whose event.success equals false") for n in (20, 30, 45, 60)],
    Feature("f.last_memo", TR, "account_id", "latest:memo"),
    Feature("f.last_out_memo", frozenset({"TRANSFER", "MFS_CASHOUT"}), "account_id", "latest:memo"),
    Feature("f.last_reset_method", frozenset({"PASSWORD_RESET"}), "customer.id", "latest:method"),
    Feature("f.mins_since_device_change", frozenset({"DEVICE_CHANGE"}), "customer.id", "mins_since"),
    Feature("f.mins_since_fail", LOGIN, "customer.id", "mins_since",
            filter=_success_is(False), filter_text="whose event.success equals false"),
    Feature("f.mins_since_login", LOGIN, "customer.id", "mins_since",
            filter=_success_is(True), filter_text="whose event.success equals true"),
    Feature("f.mins_since_out", OUT4, "account_id", "mins_since"),
    Feature("f.mins_since_reset", frozenset({"PASSWORD_RESET"}), "customer.id", "mins_since"),
    Feature("f.mins_since_sim_swap", frozenset({"SIM_SWAP"}), "customer.id", "mins_since"),
    Feature("f.new_device", frozenset({"DEVICE_CHANGE"}), "customer.id", "latest:new_device_id"),
    Feature("f.out_cnt_60m", OUT4, "account_id", "count", 60),
    *[Feature(f"f.out_count_{n}m", OUT4, "account_id", "count", n) for n in (10, 15, 20, 25, 30)],
    Feature("f.out_new_sum_90m", TR, "account_id", "sum:amount", 90,
            filter=_first_seen_missing, filter_text="whose event.counterparty.first_seen is missing or null"),
    Feature("f.out_sum_30m_inc", OUT4, "account_id", "sum:amount", 30, True),
    *[Feature(f"f.out_sum_{n}m", OUT4, "account_id", "sum:amount", n) for n in (15, 30, 60, 90)],
    Feature("f.payers_60m", TR, "counterparty.account_id", "distinct:account_id", 60),
    Feature("f.senders_15m", TR, "counterparty.account_id", "distinct:account_id", 15, True),
    Feature("f.senders_to_cp_60m", TR, "counterparty.account_id", "distinct:account_id", 60, True),
    Feature("f.small_card_10m", CARD, "card_id", "count", 10,
            filter=_amount_lte(100), filter_text="whose event.amount is at most 100"),
    Feature("f.tr_max_60m", TR, "account_id", "max:amount", 60),
]
FEATURES: dict[str, Feature] = {f.name: f for f in _F}

_TYPE_PLAIN = {
    "TRANSFER": "transfers", "MFS_CASHOUT": "MFS cash-outs", "CARD_TXN": "card payments",
    "BILL_PAY": "bill payments", "LOGIN": "logins", "SIM_SWAP": "SIM swaps",
    "DEVICE_CHANGE": "device changes", "PASSWORD_RESET": "password resets",
}
_TYPE_ORDER = ["TRANSFER", "MFS_CASHOUT", "CARD_TXN", "BILL_PAY", "LOGIN", "SIM_SWAP", "DEVICE_CHANGE", "PASSWORD_RESET"]
_KEY_PLAIN = {
    "account_id": "account (account_id)", "customer.id": "customer (customer.id)", "card_id": "card (card_id)",
    "device_id": "device (device_id)", "counterparty.account_id": "payee account (counterparty.account_id)",
}


def feature_meaning(f: Feature) -> str:
    """Render a feature's meaning in the words of the keyword table."""
    types = [t for t in _TYPE_ORDER if t in f.types]
    kinds = " or ".join(_TYPE_PLAIN[t] for t in types)
    codes = ", ".join(types)
    what = f"earlier {kinds} ({codes}) of the same {_KEY_PLAIN[f.key]}"
    if f.filter_text:
        what += " " + f.filter_text
    window = f", whose time is in the {f.window} minutes before this event (both ends of the window included)" if f.window else ""
    cur = " The current event also counts if it qualifies." if f.include_current else " The current event does not count."
    if f.agg == "count":
        return f"Number of {what}{window}.{cur} 0 if none."
    if f.agg.startswith("distinct:"):
        p = f.agg.split(":", 1)[1]
        return f"Number of different values of event.{p} among the {what}{window}.{cur} 0 if none."
    if f.agg.startswith("sum:"):
        return f"Sum of event.amount over the {what}{window}; events without event.amount are skipped.{cur} 0 if none."
    if f.agg.startswith("max:"):
        return f"Largest event.amount among the {what}{window}.{cur} Missing if none."
    if f.agg.startswith("latest:"):
        p = f.agg.split(":", 1)[1]
        return f"The event.{p} of the latest {what}. Missing if there is none, or if that event has no event.{p}."
    if f.agg == "mins_since":
        return f"Whole minutes, rounded down, from the latest {what} to this event. Missing if there is none."
    raise ValueError(f.agg)


# Families with published windows. A window not listed here is undefined (missing), never rounded.
FAMILY_WINDOWS = {
    "f.failed_logins": (20, 30, 45, 60),
    "f.out_count": (10, 15, 20, 25, 30),
    "f.out_sum": (15, 30, 60, 90),
}

_WINDOWED = re.compile(r"^f\.[a-z_]+_\d+m(_inc)?$")


def is_known(name: str) -> bool:
    if name in BUILTINS or name in FEATURES:
        return True
    if name.startswith("event."):
        return name[6:] in EVENT_FIELDS
    return False


def is_acceptable_unknown(name: str) -> bool:
    """Names that deliberately stand for something the table does not define."""
    return name.startswith("undefined.") or bool(_WINDOWED.match(name))


def is_emitted(name: str) -> bool:
    """Facts that go into the response `facts` object."""
    return name in BUILTINS or name in FEATURES
