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
class Ledger:
    """Per-night account balances, freezes, holds, and confirmed fraud payees."""

    balances: dict[str, int]
    hold_capacity_per_hour: int
    frozen: set[str] = field(default_factory=set)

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

        # Step 4: Rule engine (default APPROVE when no rules are evaluated).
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

        # Step 6: Freeze (step 5 HOLD capacity added in next commit).
        actions: list[dict[str, str]] = []
        if decision == "DECLINE" and freeze:
            actions = [{"type": "FREEZE", "account_id": account_id}]
            self.frozen.add(account_id)

        # Step 7: Apply and store.
        if decision == "APPROVE":
            self.balances[account_id] -= amount

        bal = self.balances[account_id]
        return {
            "decision": decision,
            "reason_codes": reason_codes,
            "matched_rules": matched_rules,
            "actions": actions,
            "balance_after": bal,
            "facts": facts,
            "explanation": (
                f"{decision} {ev_type} of {amount} on {account_id} "
                f"({','.join(reason_codes)}); balance_after={bal}."
            ),
        }
