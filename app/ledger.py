"""Bank ledger and 7-step decision pipeline for Night Watch."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Callable

from app.validation import MONEY_IN_TYPES


@dataclass
class RuleEvalResult:
    """Output of step 4 rule engine evaluation."""

    decision: str
    reason_codes: list[str]
    matched_rules: list[str]
    freeze: bool
    facts: dict[str, Any]


RuleEvalFn = Callable[[dict[str, Any]], RuleEvalResult]


@dataclass
class HoldRecord:
    """Open or resolved HOLD reservation."""

    seq: int
    account_id: str
    amount: int
    event_type: str
    internal_counterparty_id: str | None = None
    status: str = "OPEN"


@dataclass
class Ledger:
    """Per-night account balances, freezes, holds, and confirmed fraud payees."""

    balances: dict[str, int]
    hold_capacity_per_hour: int
    frozen: set[str] = field(default_factory=set)
    holds: dict[int, HoldRecord] = field(default_factory=dict)
    hold_counts_by_hour: dict[str, int] = field(default_factory=dict)
    confirmed_fraud_payees: set[str] = field(default_factory=set)
    processed_transfers: dict[int, str] = field(default_factory=dict)

    @classmethod
    def from_config(cls, config: dict[str, Any]) -> Ledger:
        """Initialize ledger state from SESSION_START config."""
        balances = {
            acc["account_id"]: acc["balance"] for acc in config["accounts"]
        }
        return cls(
            balances=balances,
            hold_capacity_per_hour=config["hold_capacity_per_hour"],
        )

    def available_balance(self, account_id: str) -> int:
        """Return current available balance for account_id."""
        return self.balances[account_id]

    def process_money_event(
        self,
        event: dict[str, Any],
        rule_eval_fn: RuleEvalFn | None = None,
    ) -> dict[str, Any]:
        """Execute steps 1-7 of the bank decision pipeline."""
        ev_type = event["type"]
        account_id = event["account_id"]
        amount: int = event["amount"]
        seq: int = event["seq"]

        if ev_type == "TRANSFER":
            self.processed_transfers[seq] = event["counterparty"]["account_id"]

        # Step 1: Money coming in (always credited, even into a frozen account).
        if ev_type in MONEY_IN_TYPES:
            self.balances[account_id] += amount
            bal = self.balances[account_id]
            return {
                "decision": "APPROVE",
                "reason_codes": ["NONE"],
                "matched_rules": [],
                "actions": [],
                "balance_after": bal,
                "explanation": (
                    f"APPROVE {ev_type} of {amount} into {account_id}; "
                    f"balance_after={bal}."
                ),
            }

        # Step 2: Frozen account.
        if account_id in self.frozen:
            bal = self.balances[account_id]
            return {
                "decision": "DECLINE",
                "reason_codes": ["ACCOUNT_FROZEN"],
                "matched_rules": [],
                "actions": [],
                "balance_after": bal,
                "explanation": (
                    f"DECLINE {ev_type} of {amount} on frozen account {account_id}; "
                    f"balance_after={bal}."
                ),
            }

        # Step 3: Funds.
        if self.balances[account_id] < amount:
            bal = self.balances[account_id]
            return {
                "decision": "DECLINE",
                "reason_codes": ["INSUFFICIENT_FUNDS"],
                "matched_rules": [],
                "actions": [],
                "balance_after": bal,
                "explanation": (
                    f"DECLINE {ev_type} of {amount} on {account_id} due to "
                    f"INSUFFICIENT_FUNDS (available={bal}); balance_after={bal}."
                ),
            }

        # Step 4: Rule engine.
        if rule_eval_fn is not None:
            eval_res = rule_eval_fn(event)
            decision = eval_res.decision
            reason_codes = list(eval_res.reason_codes)
            matched_rules = list(eval_res.matched_rules)
            freeze = eval_res.freeze
            facts = dict(eval_res.facts)
        else:
            decision = "APPROVE"
            reason_codes = ["NONE"]
            matched_rules = []
            freeze = False
            facts = {}

        # Step 5: Hold capacity (per Dhaka hour YYYY-MM-DDTHH).
        if decision == "HOLD":
            hour_key = event["ts"][:13]
            used = self.hold_counts_by_hour.get(hour_key, 0)
            if used >= self.hold_capacity_per_hour:
                decision = "APPROVE"
                reason_codes = ["HOLD_CAPACITY_EXCEEDED"]
            else:
                self.hold_counts_by_hour[hour_key] = used + 1

        # Step 6: Freeze.
        actions: list[dict[str, str]] = []
        if decision == "DECLINE" and freeze:
            actions = [{"type": "FREEZE", "account_id": account_id}]
            self.frozen.add(account_id)

        # Step 7: Apply and store.
        internal_cp = (
            event["counterparty"]["account_id"]
            if (ev_type == "TRANSFER" and event["rail"] == "INTERNAL")
            else None
        )
        if decision == "APPROVE":
            self.balances[account_id] -= amount
            if internal_cp is not None:
                self.balances[internal_cp] += amount
        elif decision == "HOLD":
            self.balances[account_id] -= amount
            self.holds[seq] = HoldRecord(
                seq=seq,
                account_id=account_id,
                amount=amount,
                event_type=ev_type,
                internal_counterparty_id=internal_cp,
            )

        bal = self.balances[account_id]
        if matched_rules:
            head = f"{decision} by {', '.join(matched_rules)} ({', '.join(reason_codes)})"
        else:
            head = f"{decision} by default ({', '.join(reason_codes)})"
        if facts:
            facts_str = ", ".join(
                f"{k}={'null' if v is None else ('true' if v is True else ('false' if v is False else v))}"
                for k, v in facts.items()
            )
            explanation = f"{head}; facts: {facts_str}."
        else:
            explanation = f"{head}."
        return {
            "decision": decision,
            "reason_codes": reason_codes,
            "matched_rules": matched_rules,
            "actions": actions,
            "balance_after": bal,
            "facts": facts,
            "explanation": explanation,
        }

    def apply_analyst_verdict(self, event: dict[str, Any]) -> None:
        """Apply ANALYST_VERDICT side effects to holds and confirmed_fraud_payees."""
        ref_seq: int = event["ref_seq"]
        verdict: str = event["verdict"]

        if verdict == "FRAUD" and ref_seq in self.processed_transfers:
            self.confirmed_fraud_payees.add(self.processed_transfers[ref_seq])

        hold = self.holds.get(ref_seq)
        if hold is None or hold.status != "OPEN":
            return

        if verdict == "FRAUD":
            self.balances[hold.account_id] += hold.amount
            hold.status = "RELEASED"
        elif verdict == "LEGIT":
            hold.status = "CAPTURED"
            if hold.internal_counterparty_id is not None:
                self.balances[hold.internal_counterparty_id] += hold.amount
