"""Tests for the card feature family."""

from __future__ import annotations

from app.features import compute_feature


def _card(seq: int, ts: str, amount: int, card_id: str = "CARD-1") -> dict:
    return {
        "seq": seq,
        "type": "CARD_TXN",
        "ts": ts,
        "customer": {
            "id": "C-1",
            "segment": "SALARIED",
            "age_band": "26-35",
            "account_age_days": 100,
            "last_active_days": 1,
            "avg_monthly_out": 10000,
            "home_geo": "Dhaka",
        },
        "account_id": "A-1",
        "amount": amount,
        "card_id": card_id,
        "merchant": {"id": "M-1", "category": "GROCERY", "country": "BD"},
        "entry_mode": "ONLINE",
    }


def test_card_counts_max_and_small_card() -> None:
    history = [
        _card(2, "2026-12-10T21:10:00+06:00", 8000),  # 110m ago -> only in 120m
        _card(3, "2026-12-10T22:30:00+06:00", 500),   # 30m ago -> in 30m, 120m
        _card(4, "2026-12-10T22:45:00+06:00", 50),    # 15m ago -> in 15m, 30m, 120m
        _card(5, "2026-12-10T22:50:00+06:00", 100),   # 10m ago -> in 10m, small_card (<=100)
        _card(6, "2026-12-10T22:55:00+06:00", 101),   # 5m ago -> in 5m, NOT small_card (>100)
        _card(7, "2026-12-10T22:58:00+06:00", 99999, card_id="CARD-OTHER"),
    ]
    cur = _card(8, "2026-12-10T23:00:00+06:00", 12000)

    assert compute_feature("f.card_cnt_5m", cur, history) == 1
    assert compute_feature("f.card_count_10m", cur, history) == 2
    assert compute_feature("f.card_txn_15m", cur, history) == 3
    assert compute_feature("f.card_30m", cur, history) == 4
    assert compute_feature("f.small_card_10m", cur, history) == 1  # seq 5 (100 <= 100)
    assert compute_feature("f.card_max_30m", cur, history) == 500
    assert compute_feature("f.card_max_120m", cur, history) == 12000  # include_current=True

    # Empty history for CARD-NEW
    cur_new = _card(9, "2026-12-10T23:01:00+06:00", 250, card_id="CARD-NEW")
    assert compute_feature("f.card_cnt_5m", cur_new, history) == 0
    assert compute_feature("f.card_max_30m", cur_new, history) is None
    assert compute_feature("f.card_max_120m", cur_new, history) == 250

    # Non-card event has no card_id -> missing (None)
    non_card = {"seq": 10, "type": "BILL_PAY", "ts": "2026-12-10T23:02:00+06:00", "account_id": "A-1"}
    assert compute_feature("f.card_cnt_5m", non_card, history) is None
    assert compute_feature("f.card_max_120m", non_card, history) is None
