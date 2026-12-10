"""Built-in fact and event.<path> field computation."""

from __future__ import annotations

from datetime import date, datetime
from typing import Any

from app.ledger import Ledger
from app.validation import MONEY_OUT_TYPES


def parse_dhaka_epoch(ts: str) -> int:
    """Convert YYYY-MM-DDTHH:MM:SS+06:00 timestamp to whole epoch seconds."""
    return int(datetime.fromisoformat(ts).timestamp())


def resolve_event_path(event: dict[str, Any], path: str) -> Any:
    """Resolve event.<dotted_path> on event; return None if absent or null."""
    if not path.startswith("event."):
        return None
    parts = path.split(".")[1:]
    cur: Any = event
    for part in parts:
        if not isinstance(cur, dict) or part not in cur:
            return None
        cur = cur[part]
    return cur


def compute_builtin_fact(
    name: str,
    event: dict[str, Any],
    ledger: Ledger,
    history: list[dict[str, Any]],
) -> Any:
    """Compute one of the 8 built-in facts for the current event."""
    ev_type = event["type"]

    if name == "account.balance":
        if ev_type not in MONEY_OUT_TYPES:
            return None
        return ledger.available_balance(event["account_id"])

    if name == "txn.hour":
        if ev_type not in MONEY_OUT_TYPES:
            return None
        return int(event["ts"][11:13])

    if name == "txn.geo_is_home":
        if ev_type not in MONEY_OUT_TYPES or "geo" not in event or event["geo"] is None:
            return None
        return event["geo"] == event["customer"]["home_geo"]

    if name == "txn.amount_pct_of_monthly_avg":
        if ev_type not in MONEY_OUT_TYPES:
            return None
        avg_out = event["customer"]["avg_monthly_out"]
        return (event["amount"] * 100) // max(1, avg_out)

    if name == "counterparty.is_new":
        if ev_type != "TRANSFER":
            return None
        return event["counterparty"]["first_seen"] is None

    if name == "counterparty.first_seen_days":
        if ev_type != "TRANSFER":
            return None
        first_seen = event["counterparty"]["first_seen"]
        if first_seen is None:
            return None
        ev_date = date.fromisoformat(event["ts"][:10])
        fs_date = date.fromisoformat(first_seen)
        return (ev_date - fs_date).days

    if name == "counterparty.confirmed_fraud":
        if ev_type != "TRANSFER":
            return None
        return event["counterparty"]["account_id"] in ledger.confirmed_fraud_payees

    if name == "counterparty.mins_since_beneficiary_add":
        if ev_type != "TRANSFER":
            return None
        cust_id = event["customer"]["id"]
        cp_acc = event["counterparty"]["account_id"]
        now_epoch = parse_dhaka_epoch(event["ts"])
        for past in reversed(history):
            if (
                past["type"] == "BENEFICIARY_ADD"
                and past.get("customer", {}).get("id") == cust_id
                and past.get("beneficiary", {}).get("account_id") == cp_acc
            ):
                past_epoch = parse_dhaka_epoch(past["ts"])
                return (now_epoch - past_epoch) // 60
        return None

    return None
