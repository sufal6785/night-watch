"""Tests for raw-body JSON parsing and event schema validation."""

from __future__ import annotations

import copy
import json

import httpx
import pytest

from app.main import app


def _session_start() -> dict:
    return {
        "session_id": "S-VAL",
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
    }


def _customer() -> dict:
    return {
        "id": "C-1",
        "segment": "SALARIED",
        "age_band": "26-35",
        "account_age_days": 100,
        "last_active_days": 0,
        "avg_monthly_out": 0,
        "home_geo": "Dhaka",
    }


def _transfer() -> dict:
    return {
        "session_id": "S-VAL",
        "seq": 2,
        "type": "TRANSFER",
        "ts": "2026-12-10T22:05:00+06:00",
        "received_at": "2026-12-10T22:05:01+06:00",
        "customer": _customer(),
        "account_id": "A-1",
        "amount": 500,
        "rail": "NPSB",
        "device_id": "D-1",
        "geo": "Dhaka",
        "counterparty": {
            "account_id": "X-1",
            "bank": "DBBL",
            "name": "Karim",
            "first_seen": None,
        },
        "extra_ignored_field": {"nested": 123},
    }


async def _post_raw(raw: bytes | str) -> httpx.Response:
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        return await client.post(
            "/decide",
            content=raw,
            headers={"content-type": "application/json"},
        )


@pytest.mark.anyio
@pytest.mark.parametrize(
    "payload",
    [
        b"",
        b"{bad json",
        b"[]",
        b"123",
        b'"hello"',
        b"null",
        b'{"a": NaN}',
        b'{"a": Infinity}',
        b'{"a": -Infinity}',
        b"\xff\xfe",
    ],
)
async def test_malformed_json(payload: bytes) -> None:
    resp = await _post_raw(payload)
    assert resp.status_code == 400
    assert resp.json() == {"error": "MALFORMED_JSON"}


@pytest.mark.anyio
async def test_unknown_type_and_missing_type() -> None:
    resp = await _post_raw(json.dumps({"seq": 1}))
    assert resp.status_code == 400
    assert resp.json() == {"error": "MISSING_FIELD"}

    resp = await _post_raw(json.dumps({"type": None}))
    assert resp.status_code == 400
    assert resp.json() == {"error": "MISSING_FIELD"}

    resp = await _post_raw(json.dumps({"type": "CRYPTO_PAY"}))
    assert resp.status_code == 400
    assert resp.json() == {"error": "UNKNOWN_TYPE"}


@pytest.mark.anyio
async def test_missing_required_fields() -> None:
    ev = _transfer()
    del ev["customer"]["home_geo"]
    resp = await _post_raw(json.dumps(ev))
    assert resp.status_code == 400
    assert resp.json() == {"error": "MISSING_FIELD"}

    ev = _transfer()
    del ev["counterparty"]["first_seen"]
    resp = await _post_raw(json.dumps(ev))
    assert resp.status_code == 400
    assert resp.json() == {"error": "MISSING_FIELD"}

    ev = _transfer()
    ev["amount"] = None
    resp = await _post_raw(json.dumps(ev))
    assert resp.status_code == 400
    assert resp.json() == {"error": "MISSING_FIELD"}


@pytest.mark.anyio
async def test_invalid_field_cases() -> None:
    cases = []

    # bool is not int, float rejected, non-positive amount, seq < 1
    for bad_amt in (0, -10, True, False, 10.5):
        ev = _transfer()
        ev["amount"] = bad_amt
        cases.append(ev)

    for bad_seq in (0, -1, True, 1.0):
        ev = _transfer()
        ev["seq"] = bad_seq
        cases.append(ev)

    # bad timestamps
    for bad_ts in (
        "2026-12-10T22:05:00Z",
        "2026-12-10T22:05:00+00:00",
        "2026-02-30T22:05:00+06:00",
        "2026-12-10 22:05:00+06:00",
        "2026-12-10T24:00:00+06:00",
    ):
        ev = _transfer()
        ev["ts"] = bad_ts
        cases.append(ev)

    # bad enums & dates
    ev = _transfer()
    ev["rail"] = "SWIFT"
    cases.append(ev)

    ev = _transfer()
    ev["counterparty"]["first_seen"] = "2026-02-29"
    cases.append(ev)

    ev = _transfer()
    ev["customer"]["segment"] = "VIP"
    cases.append(ev)

    ev = _transfer()
    ev["customer"]["age_band"] = "18-30"
    cases.append(ev)

    ev = _transfer()
    ev["memo"] = 123
    cases.append(ev)

    # LOGIN success must be bool (0/1 rejected)
    for bad_bool in (0, 1, "true"):
        login = {
            "session_id": "S-VAL",
            "seq": 2,
            "type": "LOGIN",
            "ts": "2026-12-10T22:05:00+06:00",
            "received_at": "2026-12-10T22:05:01+06:00",
            "customer": _customer(),
            "device_id": "D-1",
            "geo": "Dhaka",
            "success": bad_bool,
        }
        cases.append(login)

    for case in cases:
        resp = await _post_raw(json.dumps(case))
        assert resp.status_code == 400, case
        assert resp.json() == {"error": "INVALID_FIELD"}, case


@pytest.mark.anyio
async def test_valid_events_with_extra_fields_and_optional_memo() -> None:
    r_start = await _post_raw(json.dumps(_session_start()))
    assert r_start.status_code == 200
    assert r_start.json()["decision"] == "ACK"

    r_tr = await _post_raw(json.dumps(_transfer()))
    assert r_tr.status_code == 200
    assert r_tr.json()["decision"] == "APPROVE"

    ev_null_memo = copy.deepcopy(_transfer())
    ev_null_memo["seq"] = 3
    ev_null_memo["memo"] = None
    ev_null_memo["counterparty"]["first_seen"] = "2024-02-29"  # leap year valid
    resp = await _post_raw(json.dumps(ev_null_memo))
    assert resp.status_code == 200
