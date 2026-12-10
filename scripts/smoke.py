"""Live smoke script: checks /health, replays Night_Watch_Night_0.json, and verifies concurrency."""

from __future__ import annotations

import asyncio
import copy
import json
import sys
import uuid
from pathlib import Path
from typing import Any

import httpx


def _assert_delivery_matches(
    seq: int, resp: httpx.Response, expected_status: int, expected_body: dict[str, Any]
) -> None:
    if resp.status_code != expected_status:
        raise AssertionError(
            f"seq {seq}: expected status {expected_status}, got {resp.status_code}: {resp.text}"
        )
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
            if actual.get(field) != expected_body[field]:
                raise AssertionError(
                    f"seq {seq} field {field!r}: expected {expected_body[field]!r}, got {actual.get(field)!r}"
                )
    if "balance_after" in expected_body:
        assert isinstance(actual.get("explanation"), str) and actual["explanation"]


async def run_smoke(base_url: str, fresh_session: bool = False) -> None:
    """Run health check, Night 0 replay, and concurrency stress test against base_url."""
    base_url = base_url.rstrip("/")
    night0_path = Path(__file__).resolve().parent.parent / "Night_Watch_Night_0.json"
    night0 = json.loads(night0_path.read_text(encoding="utf-8"))
    deliveries = copy.deepcopy(night0["deliveries"])

    if fresh_session:
        sid = f"S-SMOKE-{uuid.uuid4().hex[:8]}"
        for d in deliveries:
            d["event"]["session_id"] = sid

    async with httpx.AsyncClient(base_url=base_url, timeout=15.0) as client:
        # 1. /health
        h = await client.get("/health")
        assert h.status_code == 200 and h.json() == {"status": "ok"}, f"/health failed: {h.text}"
        print("[OK] GET /health -> 200 {'status': 'ok'}")

        # 2. Night 0 replay (ooo wave sent concurrently: seq 4 first, seq 3 ~50ms later)
        i = 0
        while i < len(deliveries):
            d = deliveries[i]
            if d.get("wave") == "ooo":
                block_id = d.get("block")
                wave_items: list[dict[str, Any]] = []
                while (
                    i < len(deliveries)
                    and deliveries[i].get("wave") == "ooo"
                    and deliveries[i].get("block") == block_id
                ):
                    wave_items.append(deliveries[i])
                    i += 1

                # File order in Night 0 is [3, 4], wave order in Night 0 is [4, 3]
                by_seq = {item["event"]["seq"]: item for item in wave_items}
                ooo_order = night0["waves"][block_id]["order"]
                tasks: list[tuple[dict[str, Any], asyncio.Task[httpx.Response]]] = []
                for idx, s in enumerate(ooo_order):
                    if idx > 0:
                        await asyncio.sleep(0.05)
                    item = by_seq[s]
                    tasks.append(
                        (item, asyncio.create_task(client.post("/decide", json=item["event"])))
                    )
                for item, task in tasks:
                    resp = await task
                    _assert_delivery_matches(
                        item["event"]["seq"], resp, item["status"], item["body"]
                    )
            else:
                resp = await client.post("/decide", json=d["event"])
                _assert_delivery_matches(
                    d["event"]["seq"], resp, d["status"], d["body"]
                )
                i += 1
        print(f"[OK] Night 0 replay ({len(deliveries)} deliveries) matched exactly")

        # 3. 30-request concurrency stress on one account
        stress_sid = f"S-STRESS-{uuid.uuid4().hex[:8]}"
        start_ev = {
            "session_id": stress_sid,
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
                    {"account_id": "A-STRESS", "customer_id": "C-STRESS", "balance": 10000}
                ],
                "rules": {
                    "version": "R-1",
                    "default": {"decision": "APPROVE", "reason": "NONE"},
                    "rules": [],
                },
            },
        }
        r_start = await client.post("/decide", json=start_ev)
        assert r_start.status_code == 200

        async def _send_bill(seq_num: int) -> httpx.Response:
            return await client.post(
                "/decide",
                json={
                    "session_id": stress_sid,
                    "seq": seq_num,
                    "type": "BILL_PAY",
                    "ts": f"2026-12-10T22:01:{seq_num:02d}+06:00",
                    "received_at": f"2026-12-10T22:01:{seq_num:02d}+06:00",
                    "customer": {
                        "id": "C-STRESS",
                        "segment": "SALARIED",
                        "age_band": "26-35",
                        "account_age_days": 100,
                        "last_active_days": 1,
                        "avg_monthly_out": 5000,
                        "home_geo": "Dhaka",
                    },
                    "account_id": "A-STRESS",
                    "amount": 1000,
                    "biller_category": "ELECTRICITY",
                },
            )

        resps = await asyncio.gather(*(_send_bill(s) for s in range(2, 32)))
        decisions = [r.json()["decision"] for r in resps]
        assert all(r.status_code == 200 for r in resps)
        assert decisions.count("APPROVE") == 10
        assert decisions.count("DECLINE") == 20
        assert all(r.json()["balance_after"] >= 0 for r in resps)
        print("[OK] 30-request concurrency stress passed (10 APPROVE, 20 DECLINE, no overdraft)")


def main() -> None:
    if len(sys.argv) < 2:
        print("Usage: python3 scripts/smoke.py <base_url> [--fresh]", file=sys.stderr)
        sys.exit(2)
    base_url = sys.argv[1]
    fresh = "--fresh" in sys.argv[2:]
    asyncio.run(run_smoke(base_url, fresh_session=fresh))


if __name__ == "__main__":
    main()
