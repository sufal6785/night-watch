"""Deterministic AST linter for compiled Night Watch rules."""

from __future__ import annotations

import re
from typing import Any

from app.compiler.catalog import get_all_fact_keywords
from app.engine import CompiledRule
from app.validation import (
    AGE_BANDS,
    DECISIONS,
    ENTRY_MODES,
    RAILS,
    REASONS,
    SEGMENTS,
    VERDICTS,
    is_strict_int,
)

_ENUM_FIELD_VALUES: dict[str, frozenset[str]] = {
    "event.customer.segment": SEGMENTS,
    "event.customer.age_band": AGE_BANDS,
    "event.rail": RAILS,
    "event.entry_mode": ENTRY_MODES,
    "event.verdict": VERDICTS,
}

VALID_OPS = frozenset(
    {"eq", "neq", "gt", "gte", "lt", "lte", "in", "not_in", "contains_any", "is_missing"}
)

_OUTCOME_PHRASES: list[tuple[str, str]] = [
    ("account takeover", "ACCOUNT_TAKEOVER"),
    ("mule activity", "MULE_ACTIVITY"),
    ("social engineering scam", "SOCIAL_ENGINEERING_SCAM"),
    ("card testing", "CARD_TESTING"),
    ("dormant reactivation", "DORMANT_REACTIVATION"),
    ("no fraud reason", "NONE"),
]


def _strip_quotes(text: str) -> str:
    return re.sub(r'"(?:\\.|[^"\\])*"', '""', text)


def _extract_quoted_strings(text: str) -> list[str]:
    res: list[str] = []
    i = 0
    n = len(text)
    while i < n:
        if text[i] == '"':
            j = i + 1
            buf: list[str] = []
            while j < n:
                if text[j] == "\\" and j + 1 < n:
                    buf.append(text[j + 1])
                    j += 2
                elif text[j] == '"':
                    break
                else:
                    buf.append(text[j])
                    j += 1
            res.append("".join(buf))
            i = j + 1
        else:
            i += 1
    return res


def _walk_leaves(cond: dict[str, Any], out: list[dict[str, Any]]) -> None:
    if not isinstance(cond, dict):
        return
    if "fact" in cond:
        out.append(cond)
    elif "all" in cond and isinstance(cond["all"], list):
        for c in cond["all"]:
            _walk_leaves(c, out)
    elif "any" in cond and isinstance(cond["any"], list):
        for c in cond["any"]:
            _walk_leaves(c, out)
    elif "not" in cond:
        _walk_leaves(cond["not"], out)


def _validate_ast_shape(cond: Any, errors: list[str], depth: int = 0) -> None:
    if depth > 12:
        errors.append("Condition AST exceeds max depth.")
        return
    if not isinstance(cond, dict):
        errors.append("Condition node must be an object.")
        return
    if "fact" in cond:
        if not isinstance(cond["fact"], str) or not cond["fact"]:
            errors.append("Leaf missing valid fact string.")
        if cond.get("op") not in VALID_OPS:
            errors.append(f"Invalid operator: {cond.get('op')!r}")
        return
    if "all" in cond and isinstance(cond["all"], list):
        for c in cond["all"]:
            _validate_ast_shape(c, errors, depth + 1)
        return
    if "any" in cond and isinstance(cond["any"], list):
        for c in cond["any"]:
            _validate_ast_shape(c, errors, depth + 1)
        return
    if "not" in cond:
        _validate_ast_shape(cond["not"], errors, depth + 1)
        return
    errors.append(f"Invalid condition node keys: {list(cond.keys())}")


def lint_compiled_rule(text: str, rule: CompiledRule) -> list[str]:
    """Return a list of lint errors (empty list means valid)."""
    errors: list[str] = []

    # 1. Structure & outcome enums
    _validate_ast_shape(rule.when, errors)
    decision = rule.then.get("decision")
    reason = rule.then.get("reason")
    freeze = rule.then.get("freeze", False)
    if decision not in DECISIONS:
        errors.append(f"Invalid decision: {decision!r}")
    if reason not in REASONS:
        errors.append(f"Invalid reason: {reason!r}")
    if not isinstance(freeze, bool):
        errors.append("then.freeze must be boolean.")
    if not isinstance(rule.stop, bool):
        errors.append("stop must be boolean.")

    if errors:
        return errors

    if freeze and decision != "DECLINE":
        errors.append("freeze=true is only allowed on DECLINE rules.")

    no_quotes = _strip_quotes(text)
    no_quotes_low = no_quotes.lower()

    # 2. Outcome words check
    has_freeze_phrase = "freeze the account" in no_quotes_low
    if freeze != has_freeze_phrase:
        errors.append(
            f"freeze={freeze} disagrees with text ('freeze the account' present={has_freeze_phrase})."
        )

    if (
        "don't check any further rules" in no_quotes_low
        or "do not check any further rules" in no_quotes_low
    ):
        if not rule.stop:
            errors.append("Text says don't check any further rules, so stop must be true.")
    elif "keep checking the rest" in no_quotes_low:
        if rule.stop:
            errors.append("Text says keep checking the rest, so stop must be false.")

    if re.search(r"\bdecline\b", no_quotes_low) and decision != "DECLINE":
        errors.append(f"Text says decline, got {decision}.")
    elif re.search(r"\bhold\b", no_quotes_low) and decision != "HOLD":
        errors.append(f"Text says hold, got {decision}.")
    elif re.search(r"\bapprove\b", no_quotes_low) and decision != "APPROVE":
        errors.append(f"Text says approve, got {decision}.")

    for phrase, expected_reason in _OUTCOME_PHRASES:
        if phrase in no_quotes_low and reason != expected_reason:
            errors.append(f"Text specifies reason {expected_reason}, got {reason}.")

    # 3. Collect leaves and check fact names
    leaves: list[dict[str, Any]] = []
    _walk_leaves(rule.when, leaves)
    known_keywords = get_all_fact_keywords()

    ast_ints: list[int] = []
    ast_strings: list[str] = []
    ast_feature_nums: set[int] = set()

    for leaf in leaves:
        fact: str = leaf["fact"]
        if (
            fact not in known_keywords
            and not fact.startswith("event.")
            and not fact.startswith("unknown.")
        ):
            errors.append(f"Unknown fact keyword {fact!r} (not in catalog, event.*, or unknown.*).")

        # Window numbers in f.* or unknown.*
        for m_num in re.finditer(r"(\d+)", fact):
            ast_feature_nums.add(int(m_num.group(1)))
        if fact == "f.dev_big_60m":
            ast_feature_nums.add(10000)
        if fact == "f.small_card_10m":
            ast_feature_nums.add(100)

        val = leaf.get("value")
        op = leaf.get("op")
        if fact in _ENUM_FIELD_VALUES and op in ("eq", "neq", "in", "not_in"):
            allowed = _ENUM_FIELD_VALUES[fact]
            vals_to_check = val if isinstance(val, list) else [val]
            for elem in vals_to_check:
                if isinstance(elem, str) and elem not in allowed:
                    errors.append(f"Invalid enum value {elem!r} for {fact}.")
        if is_strict_int(val):
            ast_ints.append(val)
        elif isinstance(val, str):
            ast_strings.append(val)
        elif isinstance(val, list):
            for elem in val:
                if is_strict_int(elem):
                    ast_ints.append(elem)
                elif isinstance(elem, str):
                    ast_strings.append(elem)

    # Check window numbers in f.* actually appear in text (ignore numbered list markers like (1), (2))
    no_markers = re.sub(r"\(\d+\)", " ", no_quotes)
    text_ints_all = [int(x) for x in re.findall(r"(?<![A-Za-z0-9_])(-?\d+)(?![A-Za-z0-9_+])", no_markers)]
    text_int_set = set(text_ints_all)
    # Also include digits from e.g. 60+
    text_plus_nums = {int(x) for x in re.findall(r"(\d+)\+", no_quotes)}

    for leaf in leaves:
        fact = leaf["fact"]
        if fact.startswith("f."):
            m_win = re.search(r"_(\d+)m(?:_inc)?$", fact)
            if m_win:
                w = int(m_win.group(1))
                if w not in text_int_set:
                    errors.append(f"Feature {fact} window {w} does not appear in text.")

    # 4. Integer literal bi-directional check
    for num in ast_ints:
        if num not in text_int_set and str(num) not in text:
            errors.append(f"AST integer literal {num} does not appear in text.")

    for num in text_int_set:
        if num == 60 and "aged 60 or more" in no_quotes_low and "60+" in ast_strings:
            continue
        if (
            num not in ast_ints
            and num not in ast_feature_nums
            and num not in text_plus_nums
            and str(num) not in ast_strings
        ):
            errors.append(f"Text integer literal {num} missing from AST values or feature windows.")

    # 5. Double-quoted strings check
    quoted_in_text = _extract_quoted_strings(text)
    for q in quoted_in_text:
        if q not in ast_strings:
            errors.append(f"Quoted string {q!r} missing from AST string values.")

    # 6. Boundary word sanity check
    boundary_checks = [
        (r"(-?\d+)(?:\s+(?:taka|minutes?|times?|days?))?(?:\s+ago)?\s+or\s+more\b", "gte", None),
        (r"\bat\s+least\s+(-?\d+)\b", "gte", {10000}),
        (r"(-?\d+)(?:\s+(?:taka|minutes?|times?|days?))?(?:\s+ago)?\s+or\s+less\b", "lte", None),
        (r"\bno\s+more\s+than\s+(-?\d+)\b", "lte", None),
        (r"\bat\s+most\s+(-?\d+)\b", "lte", {100}),
        (r"(?<!\bno\s)\bmore\s+than\s+(-?\d+)\b", "gt", None),
        (r"\bless\s+than\s+(-?\d+)\b", "lt", None),
    ]
    for pat, expected_op, embedded_ok in boundary_checks:
        for m in re.finditer(pat, no_quotes_low):
            val = int(m.group(1))
            if embedded_ok and val in embedded_ok:
                continue
            # Exception: "aged 60 or more" -> "60+"
            if val == 60 and "aged 60 or more" in no_quotes_low and "60+" in ast_strings:
                continue
            has_match = any(
                leaf.get("op") == expected_op and leaf.get("value") == val
                for leaf in leaves
            )
            if not has_match:
                errors.append(
                    f"Boundary phrase '{m.group(0)}' expects op={expected_op}, value={val}."
                )

    return errors
