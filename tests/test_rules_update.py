"""Tests for RULES_UPDATE, mid-night rule replacement, and 422 failed-compile behavior."""

from __future__ import annotations

import asyncio

import httpx
import pytest

from app.compiler.llm import CompilationFailedError, RuleCompiler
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


def _session_start(rules: list[dict], default_decision: str = "APPROVE", default_reason: str = "NONE") -> dict:
    return {
        "session_id": "S-RU",
        "seq": 1,
        "type": "SESSION_START",
        "ts": "2026-12-10T22:00:00+06:00",
        "received_at": "2026-12-10T22:00:01+06:00",
        "config": {
            "night_start": "2026-12-10T22:00:00+06:00",
            "night_end": "2026-12-11T04:00:00+06:00",
            "hold_capacity_per_hour": 5,
            "gap_timeout_ms": 200,
            "accounts": [
                {"account_id": "A-1", "customer_id": "C-1", "balance": 100000}
            ],
            "rules": {
                "version": "R-1",
                "default": {"decision": default_decision, "reason": default_reason},
                "rules": rules,
            },
        },
    }


def _transfer(seq: int, ts: str, amount: int) -> dict:
    return {
        "session_id": "S-RU",
        "seq": seq,
        "type": "TRANSFER",
        "ts": ts,
        "received_at": ts,
        "customer": _customer(),
        "account_id": "A-1",
        "amount": amount,
        "rail": "NPSB",
        "device_id": "D-1",
        "geo": "Dhaka",
        "counterparty": {
            "account_id": "X-1",
            "bank": "EBL",
            "name": "Payee",
            "first_seen": None,
        },
    }


@pytest.mark.anyio
async def test_rules_update_replaces_ruleset_and_preserves_duplicate_answers() -> None:
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        # Start with rule: amount >= 20000 -> HOLD
        r1 = await client.post(
            "/decide",
            json=_session_start(
                [
                    {
                        "id": "R-1",
                        "priority": 10,
                        "enabled": True,
                        "text": "If the amount is 20000 Taka or more, then hold it as an account takeover, and keep checking the rest.",
                    }
                ]
            ),
        )
        assert r1.status_code == 200

        # seq 2: failed login BEFORE RULES_UPDATE
        await client.post(
            "/decide",
            json={
                "session_id": "S-RU",
                "seq": 2,
                "type": "LOGIN",
                "ts": "2026-12-10T22:10:00+06:00",
                "received_at": "2026-12-10T22:10:01+06:00",
                "customer": _customer(),
                "device_id": "D-1",
                "geo": "Dhaka",
                "success": False,
            },
        )

        # seq 3: transfer of 5000 -> APPROVE under R-1
        tr3 = _transfer(3, "2026-12-10T22:15:00+06:00", 5000)
        r3 = await client.post("/decide", json=tr3)
        assert r3.status_code == 200
        assert r3.json()["decision"] == "APPROVE"

        # seq 4: RULES_UPDATE -> new rule reads f.failed_logins_30m >= 1
        r4 = await client.post(
            "/decide",
            json={
                "session_id": "S-RU",
                "seq": 4,
                "type": "RULES_UPDATE",
                "ts": "2026-12-10T22:20:00+06:00",
                "received_at": "2026-12-10T22:20:01+06:00",
                "rules": {
                    "version": "R-2",
                    "default": {"decision": "APPROVE", "reason": "NONE"},
                    "rules": [
                        {
                            "id": "R-NEW",
                            "priority": 10,
                            "enabled": True,
                            "text": "If the customer has failed to log in 1 or more times in the 30 minutes before this event, then decline it as an account takeover, and don't check any further rules.",
                        }
                    ],
                },
            },
        )
        assert r4.status_code == 200

        # seq 5: transfer of 5000 -> sees seq 2 login from BEFORE RULES_UPDATE -> DECLINE!
        r5 = await client.post("/decide", json=_transfer(5, "2026-12-10T22:25:00+06:00", 5000))
        assert r5.status_code == 200
        b5 = r5.json()
        assert b5["decision"] == "DECLINE"
        assert b5["matched_rules"] == ["R-NEW"]
        assert b5["facts"] == {"f.failed_logins_30m": 1}

        # Duplicate of seq 3 AFTER RULES_UPDATE still returns original APPROVE!
        r3_dup = await client.post("/decide", json=tr3)
        assert r3_dup.status_code == 200
        assert r3_dup.json() == r3.json()


@pytest.mark.anyio
async def test_failed_session_start_422_keeps_night_with_default() -> None:
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        start = _session_start(
            [{"id": "R-BAD", "priority": 1, "enabled": True, "text": "unparseable gibberish"}],
            default_decision="HOLD",
            default_reason="MULE_ACTIVITY",
        )
        r1 = await client.post("/decide", json=start)
        assert r1.status_code == 422
        assert r1.json() == {"error": "COMPILATION_FAILED"}

        # Duplicate SESSION_START gets cached 422
        r1_dup = await client.post("/decide", json=start)
        assert r1_dup.status_code == 422
        assert r1_dup.json() == {"error": "COMPILATION_FAILED"}

        # Night still exists and uses default {HOLD, MULE_ACTIVITY}
        r2 = await client.post("/decide", json=_transfer(2, "2026-12-10T22:05:00+06:00", 1000))
        assert r2.status_code == 200
        b2 = r2.json()
        assert b2["decision"] == "HOLD"
        assert b2["reason_codes"] == ["MULE_ACTIVITY"]
        assert b2["matched_rules"] == []


@pytest.mark.anyio
async def test_failed_rules_update_422_keeps_previous_ruleset() -> None:
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        r1 = await client.post(
            "/decide",
            json=_session_start(
                [
                    {
                        "id": "R-KEEP",
                        "priority": 1,
                        "enabled": True,
                        "text": "If the amount is 5000 Taka or more, then hold it as an account takeover, and keep checking the rest.",
                    }
                ]
            ),
        )
        assert r1.status_code == 200

        bad_ru = {
            "session_id": "S-RU",
            "seq": 2,
            "type": "RULES_UPDATE",
            "ts": "2026-12-10T22:10:00+06:00",
            "received_at": "2026-12-10T22:10:01+06:00",
            "rules": {
                "version": "R-BAD",
                "default": {"decision": "APPROVE", "reason": "NONE"},
                "rules": [{"id": "R-X", "priority": 1, "enabled": True, "text": "gibberish"}],
            },
        }
        r2 = await client.post("/decide", json=bad_ru)
        assert r2.status_code == 422
        assert r2.json() == {"error": "COMPILATION_FAILED"}

        # Duplicate gets cached 422
        r2_dup = await client.post("/decide", json=bad_ru)
        assert r2_dup.status_code == 422

        # Previous ruleset R-KEEP still in force!
        r3 = await client.post("/decide", json=_transfer(3, "2026-12-10T22:15:00+06:00", 5000))
        assert r3.status_code == 200
        assert r3.json()["decision"] == "HOLD"
        assert r3.json()["matched_rules"] == ["R-KEEP"]


@pytest.mark.anyio
async def test_ooo_rules_update_precompiles_while_waiting() -> None:
    class SlowCompiler(RuleCompiler):
        async def compile_ruleset(self, raw_ruleset, budget_s=None):
            await asyncio.sleep(0.05)
            return await super().compile_ruleset(raw_ruleset, budget_s=budget_s)

    session_manager.set_compiler(SlowCompiler(providers=[]))
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        await client.post("/decide", json=_session_start([]))

        ru_task = asyncio.create_task(
            client.post(
                "/decide",
                json={
                    "session_id": "S-RU",
                    "seq": 3,
                    "type": "RULES_UPDATE",
                    "ts": "2026-12-10T22:10:00+06:00",
                    "received_at": "2026-12-10T22:10:01+06:00",
                    "rules": {
                        "version": "R-2",
                        "default": {"decision": "APPROVE", "reason": "NONE"},
                        "rules": [
                            {
                                "id": "R-OOO",
                                "priority": 1,
                                "enabled": True,
                                "text": "If the amount is 1000 Taka or more, then decline it as card testing, and don't check any further rules.",
                            }
                        ],
                    },
                },
            )
        )
        await asyncio.sleep(0.06)  # Precompile finishes while seq 3 waits on gap!
        r2 = await client.post("/decide", json=_transfer(2, "2026-12-10T22:05:00+06:00", 1000))
        r3 = await ru_task
        assert r2.json()["decision"] == "APPROVE"
        assert r3.status_code == 200

        r4 = await client.post("/decide", json=_transfer(4, "2026-12-10T22:15:00+06:00", 1000))
        assert r4.json()["decision"] == "DECLINE"
        assert r4.json()["matched_rules"] == ["R-OOO"]
