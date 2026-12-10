"""Tests for built-in facts and event.<path> lookup."""

from __future__ import annotations

from app.facts import compute_builtin_fact, resolve_event_path
from app.ledger import Ledger


def _customer(avg_monthly_out: int = 10000, home_geo: str = "Dhaka") -> dict:
    return {
        "id": "C-1",
        "segment": "SALARIED",
        "age_band": "26-35",
        "account_age_days": 100,
        "last_active_days": 1,
        "avg_monthly_out": avg_monthly_out,
        "home_geo": home_geo,
    }


def _transfer(
    ts: str = "2026-12-10T23:20:00+06:00",
    amount: int = 5000,
    geo: str = "Dhaka",
    first_seen: str | None = None,
    cp_acc: str = "X-1",
    memo: str | None = "",
) -> dict:
    ev = {
        "session_id": "S-1",
        "seq": 5,
        "type": "TRANSFER",
        "ts": ts,
        "received_at": ts,
        "customer": _customer(),
        "account_id": "A-1",
        "amount": amount,
        "rail": "NPSB",
        "device_id": "D-1",
        "geo": geo,
        "counterparty": {
            "account_id": cp_acc,
            "bank": "EBL",
            "name": "Payee",
            "first_seen": first_seen,
        },
    }
    if memo is not None:
        ev["memo"] = memo
    return ev


def test_resolve_event_path() -> None:
    ev = _transfer(memo="")
    assert resolve_event_path(ev, "event.amount") == 5000
    assert resolve_event_path(ev, "event.customer.segment") == "SALARIED"
    assert resolve_event_path(ev, "event.memo") == ""
    assert resolve_event_path(ev, "event.counterparty.first_seen") is None
    assert resolve_event_path(ev, "event.merchant.category") is None
    assert resolve_event_path(ev, "account.balance") is None


def test_builtin_facts_transfer_and_non_transfer() -> None:
    ledger = Ledger(
        balances={"A-1": 25000},
        hold_capacity_per_hour=5,
        confirmed_fraud_payees={"X-FRAUD"},
    )
    history = [
        {
            "seq": 2,
            "type": "BENEFICIARY_ADD",
            "ts": "2026-12-10T23:00:30+06:00",
            "customer": _customer(),
            "beneficiary": {"account_id": "X-1", "bank": "EBL", "name": "Payee"},
        }
    ]
    ev = _transfer(
        ts="2026-12-10T23:20:00+06:00",
        amount=3333,
        geo="Rajshahi",
        first_seen="2026-12-01",
        cp_acc="X-1",
    )

    assert compute_builtin_fact("account.balance", ev, ledger, history) == 25000
    assert compute_builtin_fact("txn.hour", ev, ledger, history) == 23
    assert compute_builtin_fact("txn.geo_is_home", ev, ledger, history) is False
    assert (
        compute_builtin_fact("txn.amount_pct_of_monthly_avg", ev, ledger, history)
        == 33
    )
    assert compute_builtin_fact("counterparty.is_new", ev, ledger, history) is False
    assert (
        compute_builtin_fact("counterparty.first_seen_days", ev, ledger, history) == 9
    )
    assert (
        compute_builtin_fact("counterparty.confirmed_fraud", ev, ledger, history)
        is False
    )
    # 23:20:00 - 23:00:30 = 19m30s -> 19 full minutes
    assert (
        compute_builtin_fact(
            "counterparty.mins_since_beneficiary_add", ev, ledger, history
        )
        == 19
    )

    # Zero avg_monthly_out uses max(1, avg_monthly_out) = 1
    ev_zero = _transfer(first_seen=None, cp_acc="X-FRAUD")
    ev_zero["customer"] = _customer(avg_monthly_out=0)
    assert (
        compute_builtin_fact(
            "txn.amount_pct_of_monthly_avg", ev_zero, ledger, history
        )
        == 500000
    )
    assert (
        compute_builtin_fact("counterparty.is_new", ev_zero, ledger, history) is True
    )
    assert (
        compute_builtin_fact("counterparty.first_seen_days", ev_zero, ledger, history)
        is None
    )
    assert (
        compute_builtin_fact("counterparty.confirmed_fraud", ev_zero, ledger, history)
        is True
    )
    assert (
        compute_builtin_fact(
            "counterparty.mins_since_beneficiary_add", ev_zero, ledger, history
        )
        is None
    )

    # Non-transfer money-out event (CARD_TXN has no geo and no counterparty)
    card_ev = {
        "session_id": "S-1",
        "seq": 6,
        "type": "CARD_TXN",
        "ts": "2026-12-10T01:05:00+06:00",
        "received_at": "2026-12-10T01:05:00+06:00",
        "customer": _customer(),
        "account_id": "A-1",
        "amount": 500,
        "card_id": "CARD-1",
        "merchant": {"id": "M-1", "category": "GROCERY", "country": "BD"},
        "entry_mode": "POS",
    }
    assert compute_builtin_fact("account.balance", card_ev, ledger, history) == 25000
    assert compute_builtin_fact("txn.hour", card_ev, ledger, history) == 1
    assert compute_builtin_fact("txn.geo_is_home", card_ev, ledger, history) is None
    # Extra ignored 'geo' on CARD_TXN must still yield None for txn.geo_is_home
    card_ev_extra = {**card_ev, "geo": "Dhaka"}
    assert compute_builtin_fact("txn.geo_is_home", card_ev_extra, ledger, history) is None
    assert (
        compute_builtin_fact("counterparty.confirmed_fraud", card_ev, ledger, history)
        is None
    )
