"""Tests for AST rule engine: operators, types, Bangla NFC, priority, stop, combination, facts."""

from __future__ import annotations

import unicodedata

from app.engine import (
    CompiledRule,
    CompiledRuleset,
    combine_matched_rules,
    eval_condition,
    eval_leaf,
    evaluate_ruleset,
)
from app.ledger import Ledger


def _transfer_event(memo: str | None = "বিনিয়োগ bonus") -> dict:
    ev = {
        "session_id": "S-ENG",
        "seq": 2,
        "type": "TRANSFER",
        "ts": "2026-12-10T23:20:00+06:00",
        "received_at": "2026-12-10T23:20:01+06:00",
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
        "amount": 5000,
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
    if memo is not None:
        ev["memo"] = memo
    return ev


def test_leaf_type_strictness_and_missing_semantics() -> None:
    # true != 1, false != 0
    assert eval_leaf(True, "eq", 1) is False
    assert eval_leaf(False, "eq", 0) is False
    assert eval_leaf(True, "neq", 1) is False  # type mismatch -> False
    assert eval_leaf(True, "gt", 0) is False
    assert eval_leaf(True, "in", [1, 0]) is False
    assert eval_leaf(True, "not_in", [1, 0]) is True

    # Missing -> False for every operator except is_missing (including neq & not_in!)
    assert eval_leaf(None, "is_missing", None) is True
    assert eval_leaf(None, "eq", None) is False
    assert eval_leaf(None, "neq", "foo") is False
    assert eval_leaf(None, "not_in", []) is False
    assert eval_leaf(None, "not_in", ["a"]) is False
    assert eval_leaf(None, "contains_any", [""]) is False

    # Empty lists
    assert eval_leaf("x", "in", []) is False
    assert eval_leaf("x", "not_in", []) is True
    assert eval_leaf("x", "contains_any", []) is False
    assert eval_leaf("x", "contains_any", [""]) is True

    # Case-sensitive exact string eq/neq
    assert eval_leaf("Dhaka", "eq", "dhaka") is False
    assert eval_leaf("Dhaka ", "eq", "Dhaka") is False

    # Large integers (> 32-bit)
    assert eval_leaf(10_000_000_000, "gt", 9_999_999_999) is True


def test_bangla_nfc_and_nfd_contains_any() -> None:
    # Decomposed NFD vs precomposed NFC Bangla text
    nfc = unicodedata.normalize("NFC", "বিনিয়োগ বোনাস")
    nfd = unicodedata.normalize("NFD", "বিনিয়োগ")
    assert eval_leaf(nfc, "contains_any", [nfd]) is True


def test_not_wrapping_missing_and_empty_all_any() -> None:
    ev = _transfer_event(memo=None)
    assert eval_condition({"all": []}, ev, {}) is True
    assert eval_condition({"any": []}, ev, {}) is False
    # neq on missing is False -> not(False) is True
    assert (
        eval_condition(
            {"not": {"fact": "event.memo", "op": "neq", "value": "x"}}, ev, {}
        )
        is True
    )
    # Unknown keyword reads as missing
    assert (
        eval_condition(
            {"fact": "unknown.risk_score", "op": "gte", "value": 10}, ev, {}
        )
        is False
    )
    assert (
        eval_condition(
            {"fact": "unknown.risk_score", "op": "is_missing", "value": None}, ev, {}
        )
        is True
    )


def test_priority_codepoint_order_stop_combination_and_facts_echo() -> None:
    ruleset = CompiledRuleset(
        version="R-TEST",
        default_decision="APPROVE",
        default_reason="NONE",
        rules=[
            CompiledRule(
                id="R-DISABLED",
                priority=1,
                enabled=False,
                when={"fact": "f.card_30m", "op": "gte", "value": 0},
                then={"decision": "DECLINE", "reason": "CARD_TESTING", "freeze": True},
                stop=True,
            ),
            CompiledRule(
                id="R-B",
                priority=10,
                enabled=True,
                when={"fact": "counterparty.is_new", "op": "eq", "value": True},
                then={"decision": "HOLD", "reason": "ACCOUNT_TAKEOVER", "freeze": False},
                stop=False,
            ),
            CompiledRule(
                id="R-A",
                priority=10,
                enabled=True,
                when={"fact": "event.amount", "op": "gte", "value": 5000},
                then={"decision": "HOLD", "reason": "NONE", "freeze": False},
                stop=False,
            ),
            CompiledRule(
                id="R-C",
                priority=20,
                enabled=True,
                when={"fact": "txn.hour", "op": "eq", "value": 23},
                then={"decision": "DECLINE", "reason": "MULE_ACTIVITY", "freeze": True},
                stop=True,
            ),
            CompiledRule(
                id="R-AFTER-STOP",
                priority=30,
                enabled=True,
                when={"fact": "f.mins_since_sim_swap", "op": "is_missing", "value": None},
                then={"decision": "APPROVE", "reason": "NONE", "freeze": False},
                stop=False,
            ),
        ],
    )

    ledger = Ledger(balances={"A-1": 50000}, hold_capacity_per_hour=5)
    ev = _transfer_event()
    res = evaluate_ruleset(ruleset, ev, ledger, [])

    # Tie at priority 10 broken by codepoint: R-A before R-B, then R-C (which stops)
    assert res.matched_rules == ["R-A", "R-B", "R-C"]
    # Strictest: DECLINE > HOLD > APPROVE
    assert res.decision == "DECLINE"
    # reason_codes includes reasons ONLY from winning decision (DECLINE -> R-C), excluding HOLD reasons
    assert res.reason_codes == ["MULE_ACTIVITY"]
    assert res.freeze is True
    # facts includes ALL enabled rules' built-in/f.* facts (even R-AFTER-STOP), never event.*, never R-DISABLED
    assert res.facts == {
        "counterparty.is_new": True,
        "txn.hour": 23,
        "f.mins_since_sim_swap": None,
    }


def test_combine_all_none_reasons_keeps_single_none() -> None:
    r1 = CompiledRule(
        id="R-1",
        priority=1,
        enabled=True,
        when={"all": []},
        then={"decision": "APPROVE", "reason": "NONE", "freeze": False},
        stop=False,
    )
    decision, reasons, matched, freeze = combine_matched_rules([r1], "DECLINE", "MULE_ACTIVITY")
    assert decision == "APPROVE"
    assert reasons == ["NONE"]
    assert matched == ["R-1"]
    assert freeze is False


def test_combine_filters_reasons_to_winning_decision_and_drops_none() -> None:
    r_h1 = CompiledRule(
        id="R-H1",
        priority=1,
        enabled=True,
        when={"all": []},
        then={"decision": "HOLD", "reason": "ACCOUNT_TAKEOVER", "freeze": False},
        stop=False,
    )
    r_d_none = CompiledRule(
        id="R-D-NONE",
        priority=2,
        enabled=True,
        when={"all": []},
        then={"decision": "DECLINE", "reason": "NONE", "freeze": False},
        stop=False,
    )
    r_h2 = CompiledRule(
        id="R-H2",
        priority=3,
        enabled=True,
        when={"all": []},
        then={"decision": "HOLD", "reason": "CARD_TESTING", "freeze": False},
        stop=False,
    )
    # Winning DECLINE has only NONE -> ['NONE'], losing HOLD reasons excluded
    dec, reasons, matched, _ = combine_matched_rules([r_h1, r_d_none, r_h2], "APPROVE", "NONE")
    assert dec == "DECLINE"
    assert matched == ["R-H1", "R-D-NONE", "R-H2"]
    assert reasons == ["NONE"]

    # Two winning DECLINEs (NONE + MULE_ACTIVITY) -> NONE dropped, HOLD excluded
    r_d_mule = CompiledRule(
        id="R-D-MULE",
        priority=4,
        enabled=True,
        when={"all": []},
        then={"decision": "DECLINE", "reason": "MULE_ACTIVITY", "freeze": False},
        stop=False,
    )
    dec2, reasons2, matched2, _ = combine_matched_rules(
        [r_h1, r_d_none, r_h2, r_d_mule], "APPROVE", "NONE"
    )
    assert dec2 == "DECLINE"
    assert matched2 == ["R-H1", "R-D-NONE", "R-H2", "R-D-MULE"]
    assert reasons2 == ["MULE_ACTIVITY"]
