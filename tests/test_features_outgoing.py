"""Tests for outgoing sums/counts/memos/bills feature family."""

from __future__ import annotations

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


def _tr(
    seq: int,
    ts: str,
    amount: int,
    acc: str = "A-1",
    first_seen: str | None = None,
    memo: str | None = None,
    has_memo_key: bool = True,
) -> dict:
    ev = {
        "seq": seq,
        "type": "TRANSFER",
        "ts": ts,
        "customer": _cust(),
        "account_id": acc,
        "amount": amount,
        "rail": "NPSB",
        "device_id": "D-1",
        "geo": "Dhaka",
        "counterparty": {
            "account_id": "X-1",
            "bank": "EBL",
            "name": "Payee",
            "first_seen": first_seen,
        },
    }
    if has_memo_key:
        ev["memo"] = memo
    return ev


def _bill(seq: int, ts: str, amount: int, acc: str = "A-1") -> dict:
    return {
        "seq": seq,
        "type": "BILL_PAY",
        "ts": ts,
        "customer": _cust(),
        "account_id": acc,
        "amount": amount,
        "biller_category": "ELECTRICITY",
    }


def _cash(seq: int, ts: str, amount: int, acc: str = "A-1", memo: str | None = None) -> dict:
    ev = {
        "seq": seq,
        "type": "MFS_CASHOUT",
        "ts": ts,
        "customer": _cust(),
        "account_id": acc,
        "amount": amount,
        "agent_id": "AG-1",
        "geo": "Dhaka",
    }
    if memo is not None:
        ev["memo"] = memo
    return ev


def test_outgoing_counts_sums_windows_and_inclusive_bounds() -> None:
    history = [
        # Exactly 30m before 23:00:00 -> included in 30m, excluded from 25m/20m/15m/10m
        _tr(2, "2026-12-10T22:30:00+06:00", 1000, first_seen=None, memo="first"),
        # 20m before -> included in 20m, 25m, 30m, 60m, 90m
        _bill(3, "2026-12-10T22:40:00+06:00", 200),
        # 10m before -> included in 10m+, excluded from first_seen=null sum
        _tr(4, "2026-12-10T22:50:00+06:00", 5000, first_seen="2026-12-01", has_memo_key=False),
        # Different account -> never counts
        _tr(5, "2026-12-10T22:55:00+06:00", 9999, acc="A-2", first_seen=None),
        # Latest out event is cashout with memo "cash"
        _cash(6, "2026-12-10T22:57:30+06:00", 300, memo="cash"),
    ]
    cur = _tr(7, "2026-12-10T23:00:00+06:00", 400, first_seen=None)

    assert compute_feature("f.out_count_10m", cur, history) == 2  # seq 4, 6
    assert compute_feature("f.out_count_15m", cur, history) == 2
    assert compute_feature("f.out_count_20m", cur, history) == 3  # seq 3, 4, 6
    assert compute_feature("f.out_count_25m", cur, history) == 3
    assert compute_feature("f.out_count_30m", cur, history) == 4  # seq 2, 3, 4, 6
    assert compute_feature("f.out_cnt_60m", cur, history) == 4

    assert compute_feature("f.out_sum_15m", cur, history) == 5300
    assert compute_feature("f.out_sum_30m", cur, history) == 6500
    assert compute_feature("f.out_sum_30m_inc", cur, history) == 6900
    assert compute_feature("f.out_sum_60m", cur, history) == 6500
    assert compute_feature("f.out_sum_90m", cur, history) == 6500

    assert compute_feature("f.out_new_sum_90m", cur, history) == 1000
    assert compute_feature("f.bills_20m", cur, history) == 1
    assert compute_feature("f.tr_max_60m", cur, history) == 5000
    assert compute_feature("f.mins_since_out", cur, history) == 2  # 2m30s -> 2

    # f.last_memo looks at latest earlier TRANSFER (seq 4), which lacks memo -> None (does not look back to seq 2!)
    assert compute_feature("f.last_memo", cur, history) is None
    # f.last_out_memo looks at latest earlier TRANSFER/MFS_CASHOUT (seq 6) -> "cash"
    assert compute_feature("f.last_out_memo", cur, history) == "cash"

    # Event without account_id (LOGIN) returns None for account-keyed features
    login_ev = {"seq": 8, "type": "LOGIN", "ts": "2026-12-10T23:01:00+06:00", "customer": _cust()}
    assert compute_feature("f.out_count_10m", login_ev, history) is None
    assert compute_feature("f.out_sum_30m_inc", login_ev, history) is None

    # Unknown window -> missing
    assert compute_feature("f.out_count_45m", cur, history) is None
