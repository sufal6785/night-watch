"""Tests for cash-out, device, and payee feature families plus full catalog smoke."""

from __future__ import annotations

from app.compiler.catalog import get_feature_specs
from app.features import compute_feature


def _cust(cid: str = "C-1") -> dict:
    return {
        "id": cid,
        "segment": "SALARIED",
        "age_band": "26-35",
        "account_age_days": 100,
        "last_active_days": 1,
        "avg_monthly_out": 10000,
        "home_geo": "Dhaka",
    }


def _cash(
    seq: int, ts: str, amount: int, agent_id: str, acc: str = "A-1", cid: str = "C-1"
) -> dict:
    return {
        "seq": seq,
        "type": "MFS_CASHOUT",
        "ts": ts,
        "customer": _cust(cid),
        "account_id": acc,
        "amount": amount,
        "agent_id": agent_id,
        "geo": "Dhaka",
    }


def _tr(
    seq: int,
    ts: str,
    amount: int,
    acc: str = "A-1",
    cid: str = "C-1",
    device_id: str = "D-1",
    cp_acc: str = "X-1",
) -> dict:
    return {
        "seq": seq,
        "type": "TRANSFER",
        "ts": ts,
        "customer": _cust(cid),
        "account_id": acc,
        "amount": amount,
        "rail": "NPSB",
        "device_id": device_id,
        "geo": "Dhaka",
        "counterparty": {
            "account_id": cp_acc,
            "bank": "EBL",
            "name": "Payee",
            "first_seen": None,
        },
    }


def test_cashout_features() -> None:
    history = [
        _cash(2, "2026-12-10T21:30:00+06:00", 5000, "AG-1"),   # 90m ago
        _cash(3, "2026-12-10T22:15:00+06:00", 12000, "AG-1"),  # 45m ago
        _cash(4, "2026-12-10T22:50:00+06:00", 3000, "AG-2"),   # 10m ago
        _cash(5, "2026-12-10T22:55:00+06:00", 4000, "AG-3", acc="A-OTHER", cid="C-1"),
    ]
    cur = _cash(6, "2026-12-10T23:00:00+06:00", 2000, "AG-4")

    # f.agents_90m: AG-1, AG-2, plus current AG-4 = 3 (A-OTHER excluded)
    assert compute_feature("f.agents_90m", cur, history) == 3
    # f.cash_count_60m: keyed by customer.id -> seq 3 (45m), 4 (10m), 5 (5m) = 3
    assert compute_feature("f.cash_count_60m", cur, history) == 3
    # f.cash_max_45m: keyed by account_id -> max(12000, 3000) = 12000
    assert compute_feature("f.cash_max_45m", cur, history) == 12000
    # f.cashouts_10m: keyed by account_id -> seq 4 = 1
    assert compute_feature("f.cashouts_10m", cur, history) == 1


def test_device_and_payee_features() -> None:
    history = [
        {
            "seq": 2,
            "type": "DEVICE_CHANGE",
            "ts": "2026-12-10T22:10:00+06:00",
            "customer": _cust("C-1"),
            "old_device_id": "D-OLD",
            "new_device_id": "D-NEW",
        },
        {
            "seq": 3,
            "type": "LOGIN",
            "ts": "2026-12-10T22:20:00+06:00",
            "customer": _cust("C-2"),
            "device_id": "D-1",
            "geo": "Dhaka",
            "success": True,
        },
        _tr(4, "2026-12-10T22:30:00+06:00", 10000, acc="A-1", cid="C-1", device_id="D-1", cp_acc="X-1"),
        _tr(5, "2026-12-10T22:45:00+06:00", 9999, acc="A-2", cid="C-2", device_id="D-1", cp_acc="X-1"),
        _tr(6, "2026-12-10T22:50:00+06:00", 15000, acc="A-3", cid="C-3", device_id="D-1", cp_acc="X-1"),
    ]
    cur = _tr(7, "2026-12-10T23:00:00+06:00", 5000, acc="A-4", cid="C-4", device_id="D-1", cp_acc="X-1")

    # dev_big_60m: seq 4 (10000 >= 10000) and seq 6 (15000 >= 10000) = 2 (MFS_CASHOUT has no device_id in schema, TRANSFER has)
    assert compute_feature("f.dev_big_60m", cur, history) == 2
    # dev_people_60m: C-2 (seq 3, 5), C-1 (seq 4), C-3 (seq 6) -> 3 (current C-4 does not count)
    assert compute_feature("f.dev_people_60m", cur, history) == 3

    cur_c1 = _tr(8, "2026-12-10T23:00:00+06:00", 500, acc="A-1", cid="C-1", device_id="D-NEW", cp_acc="X-1")
    assert compute_feature("f.mins_since_device_change", cur_c1, history) == 50
    assert compute_feature("f.new_device", cur_c1, history) == "D-NEW"

    # Payee features for X-1 at 23:00:00:
    # seq 4 (30m ago, A-1), seq 5 (15m ago, A-2), seq 6 (10m ago, A-3), cur (0m ago, A-4)
    assert compute_feature("f.senders_15m", cur, history) == 3         # A-2, A-3, A-4 (inc)
    assert compute_feature("f.cp_senders_30m", cur, history) == 4      # A-1, A-2, A-3, A-4 (inc)
    assert compute_feature("f.payers_60m", cur, history) == 3          # A-1, A-2, A-3 (not inc)
    assert compute_feature("f.senders_to_cp_60m", cur, history) == 4   # A-1, A-2, A-3, A-4 (inc)


def test_all_catalog_features_callable() -> None:
    cur = _tr(2, "2026-12-10T23:00:00+06:00", 1000)
    for feat_name in get_feature_specs():
        # Should never raise regardless of event type
        compute_feature(feat_name, cur, [])
