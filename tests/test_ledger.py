"""Tests for basic ledger mechanics: money-in, frozen, insufficient funds, balance_after."""

from __future__ import annotations

import httpx
import pytest

from app.ledger import Ledger, RuleEvalResult
from app.main import app
from app.session import session_manager


def _customer() -> dict:
    return {
        "id": "C-1",
        "segment": "SALARIED",
        "age_band": "26-35",
        "account_age_days": 100,
        "last_active_days": 1,
        "avg_monthly_out": 5000,
        "home_geo": "Dhaka",
    }


def _session_start(sid: str = "S-LED", balance: int = 1000) -> dict:
    return {
        "session_id": sid,
        "seq": 1,
        "type": "SESSION_START",
        "ts": "2026-12-10T22:00:00+06:00",
        "received_at": "2026-12-10T22:00:01+06:00",
        "config": {
            "night_start": "2026-12-10T22:00:00+06:00",
            "night_end": "2026-12-11T04:00:00+06:00",
            "hold_capacity_per_hour": 2,
            "gap_timeout_ms": 1500,
            "accounts": [
                {"account_id": "A-1", "customer_id": "C-1", "balance": balance}
            ],
            "rules": {
                "version": "R-1",
                "default": {"decision": "APPROVE", "reason": "NONE"},
                "rules": [],
            },
        },
    }


@pytest.mark.anyio
async def test_money_in_and_out_and_insufficient_funds() -> None:
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        await client.post("/decide", json=_session_start(balance=1000))

        # BILL_PAY 600 -> APPROVE, balance_after=400
        r2 = await client.post(
            "/decide",
            json={
                "session_id": "S-LED",
                "seq": 2,
                "type": "BILL_PAY",
                "ts": "2026-12-10T22:05:00+06:00",
                "received_at": "2026-12-10T22:05:01+06:00",
                "customer": _customer(),
                "account_id": "A-1",
                "amount": 600,
                "biller_category": "ELECTRICITY",
            },
        )
        assert r2.status_code == 200
        b2 = r2.json()
        assert b2["decision"] == "APPROVE"
        assert b2["reason_codes"] == ["NONE"]
        assert b2["balance_after"] == 400
        assert "explanation" in b2

        # CARD_TXN 500 -> INSUFFICIENT_FUNDS, balance_after=400
        r3 = await client.post(
            "/decide",
            json={
                "session_id": "S-LED",
                "seq": 3,
                "type": "CARD_TXN",
                "ts": "2026-12-10T22:06:00+06:00",
                "received_at": "2026-12-10T22:06:01+06:00",
                "customer": _customer(),
                "account_id": "A-1",
                "amount": 500,
                "card_id": "CARD-1",
                "merchant": {"id": "M-1", "category": "GROCERY", "country": "BD"},
                "entry_mode": "POS",
            },
        )
        b3 = r3.json()
        assert b3["decision"] == "DECLINE"
        assert b3["reason_codes"] == ["INSUFFICIENT_FUNDS"]
        assert b3["matched_rules"] == []
        assert b3["actions"] == []
        assert b3["balance_after"] == 400

        # SALARY_CREDIT 1000 -> APPROVE, balance_after=1400
        r4 = await client.post(
            "/decide",
            json={
                "session_id": "S-LED",
                "seq": 4,
                "type": "SALARY_CREDIT",
                "ts": "2026-12-10T22:07:00+06:00",
                "received_at": "2026-12-10T22:07:01+06:00",
                "customer": _customer(),
                "account_id": "A-1",
                "amount": 1000,
                "source": "ACME",
            },
        )
        b4 = r4.json()
        assert b4["decision"] == "APPROVE"
        assert b4["reason_codes"] == ["NONE"]
        assert b4["balance_after"] == 1400


@pytest.mark.anyio
async def test_frozen_account_blocks_money_out_allows_money_in() -> None:
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        await client.post("/decide", json=_session_start(balance=5000))
        session_manager.get("S-LED").ledger.frozen.add("A-1")

        # Money-out declined as ACCOUNT_FROZEN even before funds check
        r2 = await client.post(
            "/decide",
            json={
                "session_id": "S-LED",
                "seq": 2,
                "type": "MFS_CASHOUT",
                "ts": "2026-12-10T22:05:00+06:00",
                "received_at": "2026-12-10T22:05:01+06:00",
                "customer": _customer(),
                "account_id": "A-1",
                "amount": 99999,
                "agent_id": "AG-1",
                "geo": "Dhaka",
            },
        )
        b2 = r2.json()
        assert b2["decision"] == "DECLINE"
        assert b2["reason_codes"] == ["ACCOUNT_FROZEN"]
        assert b2["balance_after"] == 5000

        # Money-in still credited into frozen account
        r3 = await client.post(
            "/decide",
            json={
                "session_id": "S-LED",
                "seq": 3,
                "type": "REMITTANCE_IN",
                "ts": "2026-12-10T22:06:00+06:00",
                "received_at": "2026-12-10T22:06:01+06:00",
                "customer": _customer(),
                "account_id": "A-1",
                "amount": 2000,
                "source_country": "AE",
            },
        )
        b3 = r3.json()
        assert b3["decision"] == "APPROVE"
        assert b3["balance_after"] == 7000


def _internal_transfer(seq: int, ts: str, amount: int) -> dict:
    return {
        "session_id": "S-LED",
        "seq": seq,
        "type": "TRANSFER",
        "ts": ts,
        "received_at": ts,
        "customer": _customer(),
        "account_id": "A-1",
        "amount": amount,
        "rail": "INTERNAL",
        "device_id": "D-1",
        "geo": "Dhaka",
        "counterparty": {
            "account_id": "A-2",
            "bank": "Byte City Bank",
            "name": "Receiver",
            "first_seen": None,
        },
    }


def test_hold_capacity_per_hour_and_internal_credit() -> None:
    ledger = Ledger(
        balances={"A-1": 10000, "A-2": 500},
        hold_capacity_per_hour=1,
    )

    def hold_rule(_ev: dict) -> RuleEvalResult:
        return RuleEvalResult(
            decision="HOLD",
            reason_codes=["ACCOUNT_TAKEOVER"],
            matched_rules=["R-1"],
            freeze=False,
            facts={"txn.hour": 22},
        )

    # First HOLD in hour 22 -> reserved, A-2 NOT credited yet
    r1 = ledger.process_money_event(
        _internal_transfer(2, "2026-12-10T22:10:00+06:00", 1000), hold_rule
    )
    assert r1["decision"] == "HOLD"
    assert r1["reason_codes"] == ["ACCOUNT_TAKEOVER"]
    assert r1["matched_rules"] == ["R-1"]
    assert r1["balance_after"] == 9000
    assert ledger.available_balance("A-2") == 500

    # Second HOLD in hour 22 -> capacity exceeded -> APPROVE, matched_rules preserved, A-2 credited
    r2 = ledger.process_money_event(
        _internal_transfer(3, "2026-12-10T22:55:00+06:00", 2000), hold_rule
    )
    assert r2["decision"] == "APPROVE"
    assert r2["reason_codes"] == ["HOLD_CAPACITY_EXCEEDED"]
    assert r2["matched_rules"] == ["R-1"]
    assert r2["balance_after"] == 7000
    assert ledger.available_balance("A-2") == 2500

    # New hour 23 -> capacity resets
    r3 = ledger.process_money_event(
        _internal_transfer(4, "2026-12-10T23:01:00+06:00", 1500), hold_rule
    )
    assert r3["decision"] == "HOLD"
    assert r3["reason_codes"] == ["ACCOUNT_TAKEOVER"]
    assert r3["balance_after"] == 5500
    assert ledger.available_balance("A-2") == 2500


def test_analyst_verdict_release_capture_and_confirmed_fraud() -> None:
    ledger = Ledger(
        balances={"A-1": 10000, "A-2": 0},
        hold_capacity_per_hour=1,
    )

    def hold_rule(_ev: dict) -> RuleEvalResult:
        return RuleEvalResult(
            decision="HOLD",
            reason_codes=["ACCOUNT_TAKEOVER"],
            matched_rules=["R-1"],
            freeze=False,
            facts={},
        )

    # seq 2: HELD internal transfer of 3000 -> A-1=7000, A-2=0
    ledger.process_money_event(
        _internal_transfer(2, "2026-12-10T22:10:00+06:00", 3000), hold_rule
    )
    assert ledger.available_balance("A-1") == 7000
    assert ledger.available_balance("A-2") == 0

    # LEGIT verdict on seq 2 -> captured, A-2 credited 3000, A-1 stays 7000
    ledger.apply_analyst_verdict({"ref_seq": 2, "verdict": "LEGIT"})
    assert ledger.available_balance("A-1") == 7000
    assert ledger.available_balance("A-2") == 3000
    assert "A-2" not in ledger.confirmed_fraud_payees

    # Repeated FRAUD verdict on already-captured seq 2 -> no money effect, BUT marks A-2 as confirmed fraud
    ledger.apply_analyst_verdict({"ref_seq": 2, "verdict": "FRAUD"})
    assert ledger.available_balance("A-1") == 7000
    assert ledger.available_balance("A-2") == 3000
    assert "A-2" in ledger.confirmed_fraud_payees

    # Capacity in hour 22 was NOT restored after resolving hold!
    r3 = ledger.process_money_event(
        _internal_transfer(3, "2026-12-10T22:20:00+06:00", 1000), hold_rule
    )
    assert r3["decision"] == "APPROVE"
    assert r3["reason_codes"] == ["HOLD_CAPACITY_EXCEEDED"]

    # seq 4 in hour 23: HELD transfer of 2000 to X-99 -> A-1=4000
    ext_tx = {
        "session_id": "S-LED",
        "seq": 4,
        "type": "TRANSFER",
        "ts": "2026-12-10T23:05:00+06:00",
        "received_at": "2026-12-10T23:05:01+06:00",
        "customer": _customer(),
        "account_id": "A-1",
        "amount": 2000,
        "rail": "NPSB",
        "device_id": "D-1",
        "geo": "Dhaka",
        "counterparty": {
            "account_id": "X-99",
            "bank": "DBBL",
            "name": "Mule",
            "first_seen": None,
        },
    }
    ledger.process_money_event(ext_tx, hold_rule)
    assert ledger.available_balance("A-1") == 4000

    # FRAUD verdict releases 2000 back to A-1 and flags X-99
    ledger.apply_analyst_verdict({"ref_seq": 4, "verdict": "FRAUD"})
    assert ledger.available_balance("A-1") == 6000
    assert "X-99" in ledger.confirmed_fraud_payees

    # Repeated FRAUD verdict changes nothing
    ledger.apply_analyst_verdict({"ref_seq": 4, "verdict": "FRAUD"})
    assert ledger.available_balance("A-1") == 6000

    # Verdict on future/non-existent/non-HOLD seq has no effect
    ledger.apply_analyst_verdict({"ref_seq": 99, "verdict": "FRAUD"})
    ledger.apply_analyst_verdict({"ref_seq": 3, "verdict": "FRAUD"})
    assert ledger.available_balance("A-1") == 6000


@pytest.mark.anyio
async def test_analyst_verdict_via_http() -> None:
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        await client.post("/decide", json=_session_start(balance=5000))
        r = await client.post(
            "/decide",
            json={
                "session_id": "S-LED",
                "seq": 2,
                "type": "ANALYST_VERDICT",
                "ts": "2026-12-10T22:01:00+06:00",
                "received_at": "2026-12-10T22:01:01+06:00",
                "ref_seq": 1,
                "verdict": "FRAUD",
            },
        )
        assert r.status_code == 200
        assert r.json() == {
            "decision": "ACK",
            "reason_codes": ["NONE"],
            "matched_rules": [],
            "actions": [],
        }


