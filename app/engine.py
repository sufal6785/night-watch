"""Deterministic rule engine for compiled Night Watch AST rulesets."""

from __future__ import annotations

import unicodedata
from dataclasses import dataclass
from typing import Any

from app.compiler.catalog import (
    get_builtin_fact_names,
    get_feature_specs,
    is_echoable_fact,
)
from app.facts import compute_builtin_fact, resolve_event_path
from app.features import compute_feature
from app.ledger import Ledger, RuleEvalResult
from app.validation import is_strict_int

_DECISION_SEVERITY = {"APPROVE": 0, "HOLD": 1, "DECLINE": 2}


@dataclass
class CompiledRule:
    """Single compiled rule ready for evaluation."""

    id: str
    priority: int
    enabled: bool
    when: dict[str, Any]
    then: dict[str, Any]
    stop: bool


@dataclass
class CompiledRuleset:
    """Compiled ruleset attached to a session."""

    version: str
    default_decision: str
    default_reason: str
    rules: list[CompiledRule]


def empty_ruleset_from_raw(raw_rules: dict[str, Any]) -> CompiledRuleset:
    """Create a no-rules ruleset keeping version and default (used after 422 on SESSION_START)."""
    default_obj = raw_rules["default"]
    return CompiledRuleset(
        version=raw_rules["version"],
        default_decision=default_obj["decision"],
        default_reason=default_obj["reason"],
        rules=[],
    )


def _same_json_type(a: Any, b: Any) -> bool:
    if isinstance(a, bool) and isinstance(b, bool):
        return True
    if is_strict_int(a) and is_strict_int(b):
        return True
    if isinstance(a, str) and isinstance(b, str):
        return True
    return False


def _nfc_lower(s: str) -> str:
    return unicodedata.normalize("NFC", s).lower()


def _collect_facts_from_condition(cond: dict[str, Any], out: list[str]) -> None:
    """Collect echoable fact/feature names in AST traversal order (preserving order, unique)."""
    if "fact" in cond:
        name = cond["fact"]
        if isinstance(name, str) and is_echoable_fact(name) and name not in out:
            out.append(name)
        return
    if "all" in cond:
        for child in cond["all"]:
            _collect_facts_from_condition(child, out)
        return
    if "any" in cond:
        for child in cond["any"]:
            _collect_facts_from_condition(child, out)
        return
    if "not" in cond:
        _collect_facts_from_condition(cond["not"], out)


def collect_enabled_fact_names(ruleset: CompiledRuleset) -> list[str]:
    """Collect all built-in facts and f.* features referenced by enabled rules."""
    names: list[str] = []
    enabled_rules = sorted(
        (r for r in ruleset.rules if r.enabled),
        key=lambda r: (r.priority, r.id),
    )
    for rule in enabled_rules:
        _collect_facts_from_condition(rule.when, names)
    return names


def eval_leaf(fact_val: Any, op: str, target_val: Any) -> bool:
    """Evaluate a single leaf condition with strict JSON type semantics."""
    if op == "is_missing":
        return fact_val is None

    if fact_val is None:
        return False

    if op == "eq":
        return _same_json_type(fact_val, target_val) and fact_val == target_val

    if op == "neq":
        return _same_json_type(fact_val, target_val) and fact_val != target_val

    if op in ("gt", "gte", "lt", "lte"):
        if not (is_strict_int(fact_val) and is_strict_int(target_val)):
            return False
        if op == "gt":
            return fact_val > target_val
        if op == "gte":
            return fact_val >= target_val
        if op == "lt":
            return fact_val < target_val
        return fact_val <= target_val

    if op in ("in", "not_in"):
        if not isinstance(target_val, list):
            return False
        if not (
            isinstance(fact_val, (bool, str)) or is_strict_int(fact_val)
        ):
            return False
        found = any(
            _same_json_type(fact_val, elem) and fact_val == elem
            for elem in target_val
        )
        return found if op == "in" else not found

    if op == "contains_any":
        if not isinstance(fact_val, str) or not isinstance(target_val, list):
            return False
        if not target_val:
            return False
        fact_norm = _nfc_lower(fact_val)
        for elem in target_val:
            if not isinstance(elem, str):
                continue
            if _nfc_lower(elem) in fact_norm:
                return True
        return False

    return False


def eval_condition(
    cond: dict[str, Any],
    event: dict[str, Any],
    computed_facts: dict[str, Any],
) -> bool:
    """Recursively evaluate an AST condition node."""
    if "all" in cond:
        return all(eval_condition(c, event, computed_facts) for c in cond["all"])
    if "any" in cond:
        return any(eval_condition(c, event, computed_facts) for c in cond["any"])
    if "not" in cond:
        return not eval_condition(cond["not"], event, computed_facts)

    fact_name: str = cond["fact"]
    op: str = cond["op"]
    target_val = cond.get("value")

    if fact_name.startswith("event."):
        fact_val = resolve_event_path(event, fact_name)
    elif fact_name in computed_facts:
        fact_val = computed_facts[fact_name]
    else:
        fact_val = None

    return eval_leaf(fact_val, op, target_val)


def combine_matched_rules(
    matched: list[CompiledRule],
    default_decision: str,
    default_reason: str,
) -> tuple[str, list[str], list[str], bool]:
    """Combine matched rules into (decision, reason_codes, matched_rule_ids, freeze).

    Rules (matching judge clarifications):
    - No matched rules -> (default_decision, [default_reason], [], False).
    - Strictest decision among matched rules: DECLINE > HOLD > APPROVE.
    - matched_rules lists ALL matched rule IDs in evaluation order.
    - reason_codes includes reasons ONLY from matched rules whose decision
      equals the winning decision, in evaluation order, de-duplicated, dropping
      NONE when any non-NONE reason is present; ['NONE'] if all winning reasons
      are NONE.
    - freeze is True iff final decision is DECLINE and at least one matched
      DECLINE rule has freeze=True.
    """
    if not matched:
        return default_decision, [default_reason], [], False

    decision = max(
        (r.then["decision"] for r in matched),
        key=lambda d: _DECISION_SEVERITY[d],
    )
    matched_ids = [r.id for r in matched]

    reasons_dedup: list[str] = []
    for r in matched:
        if r.then["decision"] != decision:
            continue
        reason = r.then["reason"]
        if reason not in reasons_dedup:
            reasons_dedup.append(reason)
    non_none = [r for r in reasons_dedup if r != "NONE"]
    reason_codes = non_none if non_none else ["NONE"]

    freeze = decision == "DECLINE" and any(
        r.then["decision"] == "DECLINE" and bool(r.then.get("freeze", False))
        for r in matched
    )
    return decision, reason_codes, matched_ids, freeze


def format_fact_value(val: Any) -> str:
    """Format a fact value deterministically for explanation templates."""
    if val is None:
        return "null"
    if isinstance(val, bool):
        return "true" if val else "false"
    return str(val)


def build_explanation(
    decision: str,
    matched_rules: list[str],
    reason_codes: list[str],
    facts: dict[str, Any],
) -> str:
    """Build deterministic template explanation without LLM or raw event text."""
    reasons_str = ", ".join(reason_codes)
    if matched_rules:
        head = f"{decision} by {', '.join(matched_rules)} ({reasons_str})"
    else:
        head = f"{decision} by default ({reasons_str})"
    if facts:
        facts_str = ", ".join(
            f"{k}={format_fact_value(v)}" for k, v in facts.items()
        )
        return f"{head}; facts: {facts_str}."
    return f"{head}."


def evaluate_ruleset(
    ruleset: CompiledRuleset,
    event: dict[str, Any],
    ledger: Ledger,
    history: list[dict[str, Any]],
) -> RuleEvalResult:
    """Evaluate all enabled rules in priority order and compute echoed facts."""
    builtin_names = get_builtin_fact_names()
    feature_specs = get_feature_specs()

    echo_names = collect_enabled_fact_names(ruleset)
    facts: dict[str, Any] = {}
    for name in echo_names:
        if name in builtin_names:
            facts[name] = compute_builtin_fact(name, event, ledger, history)
        elif name in feature_specs:
            facts[name] = compute_feature(name, event, history)
        else:
            facts[name] = None

    enabled_rules = sorted(
        (r for r in ruleset.rules if r.enabled),
        key=lambda r: (r.priority, r.id),
    )

    matched: list[CompiledRule] = []
    for rule in enabled_rules:
        if eval_condition(rule.when, event, facts):
            matched.append(rule)
            if rule.stop:
                break

    decision, reason_codes, matched_ids, freeze = combine_matched_rules(
        matched, ruleset.default_decision, ruleset.default_reason
    )
    return RuleEvalResult(
        decision=decision,
        reason_codes=reason_codes,
        matched_rules=matched_ids,
        freeze=freeze,
        facts=facts,
    )
