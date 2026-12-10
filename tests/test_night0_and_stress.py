"""In-process Night 0 replay and 30-request concurrency stress tests."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any

import httpx
import pytest

from app.main import app
from app.session import session_manager


def _assert_matches_expected(
    seq: int, resp: httpx.Response, expected_status: int, expected_body: dict[str, Any]
) -> None:
    assert resp.status_code == expected_status, f"seq {seq}: {resp.text}"
    actual = resp.json()
    for field in (
        "decision",
        "reason_codes",
        "matched_rules",
        "actions",
        "balance_after",
        "facts",
    ):
        if field in expected_body:
            assert actual.get(field) == expected_body[field], (
                f"seq {seq} {field}: expected {expected_body[field]!r}, got {actual.get(field)!r}"
            )
    if "balance_after" in expected_body:
        assert isinstance(actual.get("explanation"), str) and actual["explanation"]
        # Prime directive 2 & 4: never echo memo in explanation or facts
        assert "invest bonus" not in actual["explanation"]


@pytest.mark.anyio
async def test_night_0_replay_in_process() -> None:
    night0_path = Path(__file__).resolve().parent.parent / "Night_Watch_Night_0.json"
    night0 = json.loads(night0_path.read_text(encoding="utf-8"))
    deliveries = night0["deliveries"]

    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        i = 0
        while i < len(deliveries):
            d = deliveries[i]
            if d.get("wave") == "ooo":
                block_id = d.get("block")
                wave_items = []
                while (
                    i < len(deliveries)
                    and deliveries[i].get("wave") == "ooo"
                    and deliveries[i].get("block") == block_id
                ):
                    wave_items.append(deliveries[i])
                    i += 1
                by_seq = {item["event"]["seq"]: item for item in wave_items}
                ooo_order = night0["waves"][block_id]["order"]
                tasks = []
                for idx, seq_num in enumerate(ooo_order):
                    if idx > 0:
                        await asyncio.sleep(0.05)
                    item = by_seq[seq_num]
                    tasks.append(
                        (
                            item,
                            asyncio.create_task(client.post("/decide", json=item["event"])),
                        )
                    )
                for item, task in tasks:
                    resp = await task
                    _assert_matches_expected(
                        item["event"]["seq"], resp, item["status"], item["body"]
                    )
            else:
                resp = await client.post("/decide", json=d["event"])
                _assert_matches_expected(d["event"]["seq"], resp, d["status"], d["body"])
                i += 1


@pytest.mark.anyio
async def test_30_concurrent_requests_no_overdraft_and_session_isolation() -> None:
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        for sid in ("S-ISO-1", "S-ISO-2"):
            r = await client.post(
                "/decide",
                json={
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
                            {"account_id": "A-1", "customer_id": "C-1", "balance": 10000}
                        ],
                        "rules": {
                            "version": "R-1",
                            "default": {"decision": "APPROVE", "reason": "NONE"},
                            "rules": [],
                        },
                    },
                },
            )
            assert r.status_code == 200

        async def _send(sid: str, seq_num: int) -> httpx.Response:
            return await client.post(
                "/decide",
                json={
                    "session_id": sid,
                    "seq": seq_num,
                    "type": "BILL_PAY",
                    "ts": f"2026-12-10T22:01:{seq_num:02d}+06:00",
                    "received_at": f"2026-12-10T22:01:{seq_num:02d}+06:00",
                    "customer": {
                        "id": "C-1",
                        "segment": "SALARIED",
                        "age_band": "26-35",
                        "account_age_days": 100,
                        "last_active_days": 1,
                        "avg_monthly_out": 5000,
                        "home_geo": "Dhaka",
                    },
                    "account_id": "A-1",
                    "amount": 1000,
                    "biller_category": "ELECTRICITY",
                },
            )

        # Fire 30 concurrent requests for S-ISO-1 and 10 for S-ISO-2 interleaved (in reverse seq order!)
        tasks_1 = [
            asyncio.create_task(_send("S-ISO-1", s))
            for s in reversed(range(2, 32))
        ]
        tasks_2 = [
            asyncio.create_task(_send("S-ISO-2", s))
            for s in reversed(range(2, 12))
        ]
        resps_1 = await asyncio.gather(*tasks_1)
        resps_2 = await asyncio.gather(*tasks_2)

        assert all(r.status_code == 200 for r in resps_1)
        assert all(r.status_code == 200 for r in resps_2)

        decs_1 = [r.json()["decision"] for r in resps_1]
        assert decs_1.count("APPROVE") == 10
        assert decs_1.count("DECLINE") == 20
        assert all(
            r.json()["reason_codes"] == ["INSUFFICIENT_FUNDS"]
            for r in resps_1
            if r.json()["decision"] == "DECLINE"
        )
        assert session_manager.get("S-ISO-1").ledger.available_balance("A-1") == 0
        assert session_manager.get("S-ISO-2").ledger.available_balance("A-1") == 0
