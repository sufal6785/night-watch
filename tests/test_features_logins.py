"""Tests for logins, failures, SIM swap, and password reset feature family."""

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


def _login(seq: int, ts: str, device_id: str, success: bool, cid: str = "C-1") -> dict:
    return {
        "seq": seq,
        "type": "LOGIN",
        "ts": ts,
        "customer": _cust(cid),
        "device_id": device_id,
        "geo": "Dhaka",
        "success": success,
    }


def test_login_failures_devices_sim_swap_and_reset() -> None:
    history = [
        {"seq": 2, "type": "SIM_SWAP", "ts": "2026-12-10T22:00:00+06:00", "customer": _cust()},
        {"seq": 3, "type": "PASSWORD_RESET", "ts": "2026-12-10T22:05:45+06:00", "customer": _cust(), "device_id": "D-1", "method": "CALL_CENTER"},
        _login(4, "2026-12-10T22:10:00+06:00", "D-1", False),  # 50m ago
        _login(5, "2026-12-10T22:25:00+06:00", "D-2", True),   # 35m ago (success)
        _login(6, "2026-12-10T22:35:00+06:00", "D-1", False),  # 25m ago (boundary!)
        _login(7, "2026-12-10T22:45:00+06:00", "D-3", False),  # 15m ago
        _login(8, "2026-12-10T22:50:00+06:00", "D-1", False, cid="C-2"),  # other customer, same device D-1
        {
            "seq": 9,
            "type": "TRANSFER",
            "ts": "2026-12-10T22:55:00+06:00",
            "customer": _cust(),
            "account_id": "A-1",
            "amount": 2500,
            "rail": "NPSB",
            "device_id": "D-1",
            "geo": "Dhaka",
            "counterparty": {"account_id": "X-1", "bank": "EBL", "name": "P", "first_seen": None},
        },
    ]
    cur = {
        "seq": 10,
        "type": "TRANSFER",
        "ts": "2026-12-10T23:00:00+06:00",
        "customer": _cust(),
        "account_id": "A-1",
        "amount": 1000,
        "rail": "NPSB",
        "device_id": "D-1",
        "geo": "Dhaka",
        "counterparty": {"account_id": "X-1", "bank": "EBL", "name": "P", "first_seen": None},
    }

    assert compute_feature("f.failed_logins_20m", cur, history) == 1  # seq 7
    assert compute_feature("f.failed_25m", cur, history) == 2         # seq 6, 7
    assert compute_feature("f.failed_logins_30m", cur, history) == 2
    assert compute_feature("f.failed_logins_45m", cur, history) == 2
    assert compute_feature("f.failed_logins_60m", cur, history) == 3  # seq 4, 6, 7
    assert compute_feature("f.failed_logins_15m", cur, history) is None

    assert compute_feature("f.mins_since_fail", cur, history) == 15
    assert compute_feature("f.mins_since_login", cur, history) == 35
    assert compute_feature("f.devices_60m", cur, history) == 3  # D-1, D-2, D-3
    assert compute_feature("f.dev_fail_30m", cur, history) == 2  # seq 6 (C-1) + seq 8 (C-2) on D-1
    assert compute_feature("f.cust_amt_60m", cur, history) == 2500  # seq 9; LOGINs skipped
    assert compute_feature("f.mins_since_sim_swap", cur, history) == 60
    assert compute_feature("f.mins_since_reset", cur, history) == 54  # 54m15s -> 54
    assert compute_feature("f.last_reset_method", cur, history) == "CALL_CENTER"

    # Event without device_id -> dev_fail_30m is missing (None)
    bill_ev = {"seq": 11, "type": "BILL_PAY", "ts": "2026-12-10T23:01:00+06:00", "customer": _cust()}
    assert compute_feature("f.dev_fail_30m", bill_ev, history) is None
