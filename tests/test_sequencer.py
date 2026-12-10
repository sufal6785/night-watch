"""Tests for the per-session sequencer: ordering, idempotency, gap timeout, and 409s."""

from __future__ import annotations

import asyncio
import copy

import httpx
import pytest

from app.main import app
from app.session import session_manager


def _customer() -> dict:
    return {
        "id": "C-1",
        "segment": "SALARIED",
        "age_band": "26-35",
        "account_age_days": 100,
        "last_active_days": 1,
        "avg_monthly_out": 10000,
        "home_geo": "Dhaka",
    }


def _session_start(sid: str = "S-SEQ", gap_ms: int = 120) -> dict:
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
            "gap_timeout_ms": gap_ms,
            "accounts": [
                {"account_id": "A-1", "customer_id": "C-1", "balance": 50000}
            ],
            "rules": {
                "version": "R-1",
                "default": {"decision": "APPROVE", "reason": "NONE"},
                "rules": [],
            },
        },
    }


def _login(sid: str, seq: int, success: bool = True, received_at: str | None = None) -> dict:
    return {
        "session_id": sid,
        "seq": seq,
        "type": "LOGIN",
        "ts": f"2026-12-10T22:{seq:02d}:00+06:00",
        "received_at": received_at or f"2026-12-10T22:{seq:02d}:01+06:00",
        "customer": _customer(),
        "device_id": "D-1",
        "geo": "Dhaka",
        "success": success,
    }


@pytest.mark.anyio
async def test_idempotency_received_at_ignored_and_payload_mismatch() -> None:
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        start = _session_start()
        r1 = await client.post("/decide", json=start)
        assert r1.status_code == 200

        # Duplicate SESSION_START with different received_at returns cached ACK, never resets
        start_dup = copy.deepcopy(start)
        start_dup["received_at"] = "2026-12-10T22:00:09+06:00"
        ev2 = _login("S-SEQ", 2)
        await client.post("/decide", json=ev2)

        r_start_dup = await client.post("/decide", json=start_dup)
        assert r_start_dup.status_code == 200
        assert r_start_dup.json() == r1.json()
        assert len(session_manager.get("S-SEQ").history) == 2

        # Duplicate seq 2 with different received_at -> 200 cached
        ev2_dup = _login("S-SEQ", 2, received_at="2026-12-10T22:09:59+06:00")
        r2_dup = await client.post("/decide", json=ev2_dup)
        assert r2_dup.status_code == 200
        assert len(session_manager.get("S-SEQ").history) == 2

        # Same seq 2 with different payload -> 409 PAYLOAD_MISMATCH
        ev2_bad = _login("S-SEQ", 2, success=False)
        r2_bad = await client.post("/decide", json=ev2_bad)
        assert r2_bad.status_code == 409
        assert r2_bad.json() == {"error": "PAYLOAD_MISMATCH"}


@pytest.mark.anyio
async def test_out_of_order_drains_in_seq_order() -> None:
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        await client.post("/decide", json=_session_start(gap_ms=500))

        # Send seq 4, then seq 3, then seq 2
        t4 = asyncio.create_task(client.post("/decide", json=_login("S-SEQ", 4)))
        await asyncio.sleep(0.02)
        t3 = asyncio.create_task(client.post("/decide", json=_login("S-SEQ", 3)))
        await asyncio.sleep(0.02)
        t2 = asyncio.create_task(client.post("/decide", json=_login("S-SEQ", 2)))

        r2, r3, r4 = await asyncio.gather(t2, t3, t4)
        assert r2.status_code == 200
        assert r3.status_code == 200
        assert r4.status_code == 200

        seqs = [ev["seq"] for ev in session_manager.get("S-SEQ").history]
        assert seqs == [1, 2, 3, 4]


@pytest.mark.anyio
async def test_duplicate_while_pending_and_mismatch_while_pending() -> None:
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        await client.post("/decide", json=_session_start(gap_ms=500))

        t3_a = asyncio.create_task(client.post("/decide", json=_login("S-SEQ", 3)))
        await asyncio.sleep(0.02)
        t3_b = asyncio.create_task(
            client.post(
                "/decide",
                json=_login("S-SEQ", 3, received_at="2026-12-10T22:55:00+06:00"),
            )
        )
        r_mismatch = await client.post("/decide", json=_login("S-SEQ", 3, success=False))
        assert r_mismatch.status_code == 409
        assert r_mismatch.json() == {"error": "PAYLOAD_MISMATCH"}

        r2 = await client.post("/decide", json=_login("S-SEQ", 2))
        r3_a, r3_b = await asyncio.gather(t3_a, t3_b)
        assert r2.status_code == 200
        assert r3_a.status_code == 200
        assert r3_b.status_code == 200
        assert r3_a.json() == r3_b.json()
        assert [ev["seq"] for ev in session_manager.get("S-SEQ").history] == [1, 2, 3]


@pytest.mark.anyio
async def test_gap_timeout_skips_missing_and_late_arrival_is_stale() -> None:
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        await client.post("/decide", json=_session_start(gap_ms=80))

        # Send seq 3 without seq 2 -> gap timer fires at 80ms, skips 2, drains 3
        r3 = await client.post("/decide", json=_login("S-SEQ", 3))
        assert r3.status_code == 200
        assert [ev["seq"] for ev in session_manager.get("S-SEQ").history] == [1, 3]

        # Late arrival of seq 2 -> 409 STALE_SEQ
        r2_late = await client.post("/decide", json=_login("S-SEQ", 2))
        assert r2_late.status_code == 409
        assert r2_late.json() == {"error": "STALE_SEQ"}


@pytest.mark.anyio
async def test_multi_gap_chaining() -> None:
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        await client.post("/decide", json=_session_start(gap_ms=60))

        # Send seq 4 while 2 and 3 are missing -> skips 2 at 60ms, then skips 3 at 120ms, drains 4
        r4 = await client.post("/decide", json=_login("S-SEQ", 4))
        assert r4.status_code == 200
        assert [ev["seq"] for ev in session_manager.get("S-SEQ").history] == [1, 4]
        assert session_manager.get("S-SEQ").skipped == {2, 3}


@pytest.mark.anyio
async def test_invalid_400_with_future_seq_does_not_buffer_or_take_turn() -> None:
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        await client.post("/decide", json=_session_start(gap_ms=200))

        bad_ev = _login("S-SEQ", 2)
        bad_ev["success"] = "yes"
        r_bad = await client.post("/decide", json=bad_ev)
        assert r_bad.status_code == 400
        assert r_bad.json() == {"error": "INVALID_FIELD"}

        # seq 2 is still free and valid event works immediately
        r_good = await client.post("/decide", json=_login("S-SEQ", 2))
        assert r_good.status_code == 200
        assert [ev["seq"] for ev in session_manager.get("S-SEQ").history] == [1, 2]
