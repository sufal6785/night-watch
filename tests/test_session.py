"""Tests for session lifecycle, UNKNOWN_SESSION, UNKNOWN_ACCOUNT, non-money ACKs, and isolation."""

from __future__ import annotations

import httpx
import pytest

from app.main import app
from app.session import session_manager


def _customer(cid: str = "C-1") -> dict:
    return {
        "id": cid,
        "segment": "SALARIED",
        "age_band": "26-35",
        "account_age_days": 100,
        "last_active_days": 1,
        "avg_monthly_out": 10000,
        "home_geo": "Dhaka",
    }


def _session_start(sid: str = "S-1", acc_id: str = "A-1", cid: str = "C-1") -> dict:
    return {
        "session_id": sid,
        "seq": 1,
        "type": "SESSION_START",
        "ts": "2026-12-10T22:00:00+06:00",
        "received_at": "2026-12-10T22:00:01+06:00",
        "config": {
            "night_start": "2026-12-10T22:00:00+06:00",
            "night_end": "2026-12-11T04:00:00+06:00",
            "hold_capacity_per_hour": 5,
            "gap_timeout_ms": 1500,
            "accounts": [
                {"account_id": acc_id, "customer_id": cid, "balance": 50000}
            ],
            "rules": {
                "version": "R-1",
                "default": {"decision": "APPROVE", "reason": "NONE"},
                "rules": [],
            },
        },
    }


@pytest.mark.anyio
async def test_unknown_session_before_start() -> None:
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        resp = await client.post(
            "/decide",
            json={
                "session_id": "S-NOPE",
                "seq": 1,
                "type": "SIM_SWAP",
                "ts": "2026-12-10T22:01:00+06:00",
                "received_at": "2026-12-10T22:01:01+06:00",
                "customer": _customer(),
            },
        )
    assert resp.status_code == 400
    assert resp.json() == {"error": "UNKNOWN_SESSION"}


@pytest.mark.anyio
async def test_unknown_account_and_internal_counterparty() -> None:
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        await client.post("/decide", json=_session_start())

        resp = await client.post(
            "/decide",
            json={
                "session_id": "S-1",
                "seq": 2,
                "type": "BILL_PAY",
                "ts": "2026-12-10T22:02:00+06:00",
                "received_at": "2026-12-10T22:02:01+06:00",
                "customer": _customer(),
                "account_id": "A-MISSING",
                "amount": 500,
                "biller_category": "ELECTRICITY",
            },
        )
        assert resp.status_code == 400
        assert resp.json() == {"error": "UNKNOWN_ACCOUNT"}

        resp = await client.post(
            "/decide",
            json={
                "session_id": "S-1",
                "seq": 2,
                "type": "TRANSFER",
                "ts": "2026-12-10T22:02:00+06:00",
                "received_at": "2026-12-10T22:02:01+06:00",
                "customer": _customer(),
                "account_id": "A-1",
                "amount": 500,
                "rail": "INTERNAL",
                "device_id": "D-1",
                "geo": "Dhaka",
                "counterparty": {
                    "account_id": "A-OTHER-MISSING",
                    "bank": "Byte City Bank",
                    "name": "Bob",
                    "first_seen": None,
                },
            },
        )
        assert resp.status_code == 400
        assert resp.json() == {"error": "UNKNOWN_ACCOUNT"}


@pytest.mark.anyio
async def test_non_money_events_ack_history_and_isolation() -> None:
    expected_ack = {
        "decision": "ACK",
        "reason_codes": ["NONE"],
        "matched_rules": [],
        "actions": [],
    }
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        r1 = await client.post("/decide", json=_session_start("S-A", "A-1", "C-1"))
        r2 = await client.post("/decide", json=_session_start("S-B", "A-1", "C-1"))
        assert r1.json() == expected_ack
        assert r2.json() == expected_ack

        non_money = [
            {
                "session_id": "S-A",
                "seq": 2,
                "type": "LOGIN",
                "ts": "2026-12-10T22:01:00+06:00",
                "received_at": "2026-12-10T22:01:01+06:00",
                "customer": _customer(),
                "device_id": "D-1",
                "geo": "Dhaka",
                "success": True,
            },
            {
                "session_id": "S-A",
                "seq": 3,
                "type": "SIM_SWAP",
                "ts": "2026-12-10T22:02:00+06:00",
                "received_at": "2026-12-10T22:02:01+06:00",
                "customer": _customer(),
            },
            {
                "session_id": "S-A",
                "seq": 4,
                "type": "DEVICE_CHANGE",
                "ts": "2026-12-10T22:03:00+06:00",
                "received_at": "2026-12-10T22:03:01+06:00",
                "customer": _customer(),
                "old_device_id": "D-1",
                "new_device_id": "D-2",
            },
            {
                "session_id": "S-A",
                "seq": 5,
                "type": "PASSWORD_RESET",
                "ts": "2026-12-10T22:04:00+06:00",
                "received_at": "2026-12-10T22:04:01+06:00",
                "customer": _customer(),
                "device_id": "D-2",
                "method": "SMS_OTP",
            },
            {
                "session_id": "S-A",
                "seq": 6,
                "type": "BENEFICIARY_ADD",
                "ts": "2026-12-10T22:05:00+06:00",
                "received_at": "2026-12-10T22:05:01+06:00",
                "customer": _customer(),
                "beneficiary": {
                    "account_id": "X-1",
                    "bank": "DBBL",
                    "name": "Alice",
                },
            },
            {
                "session_id": "S-A",
                "seq": 7,
                "type": "SESSION_END",
                "ts": "2026-12-10T22:10:00+06:00",
                "received_at": "2026-12-10T22:10:01+06:00",
            },
        ]
        for ev in non_money:
            resp = await client.post("/decide", json=ev)
            assert resp.status_code == 200
            assert resp.json() == expected_ack

    sa = session_manager.get("S-A")
    sb = session_manager.get("S-B")
    assert sa is not None and sb is not None
    assert len(sa.history) == 7
    assert sa.ended is True
    assert len(sb.history) == 1
    assert sb.ended is False
