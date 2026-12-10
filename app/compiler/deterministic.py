"""Deterministic parser for Night Watch spoken-English rules (Rule Language §1.7)."""

from __future__ import annotations

import re
from typing import Any

from app.engine import CompiledRule, CompiledRuleset

_OUTCOME_REASONS: list[tuple[str, str]] = [
    ("account takeover", "ACCOUNT_TAKEOVER"),
    ("mule activity", "MULE_ACTIVITY"),
    ("social engineering scam", "SOCIAL_ENGINEERING_SCAM"),
    ("card testing", "CARD_TESTING"),
    ("dormant reactivation", "DORMANT_REACTIVATION"),
    ("no fraud reason", "NONE"),
]

_EVENT_TYPE_WORDS: list[tuple[str, str]] = [
    ("incoming remittance", "REMITTANCE_IN"),
    ("beneficiary add", "BENEFICIARY_ADD"),
    ("password reset", "PASSWORD_RESET"),
    ("analyst verdict", "ANALYST_VERDICT"),
    ("salary credit", "SALARY_CREDIT"),
    ("device change", "DEVICE_CHANGE"),
    ("bill payment", "BILL_PAY"),
    ("card payment", "CARD_TXN"),
    ("mfs cash-out", "MFS_CASHOUT"),
    ("sim swap", "SIM_SWAP"),
    ("transfer", "TRANSFER"),
    ("login", "LOGIN"),
]

_SEGMENT_WORDS: list[tuple[str, str]] = [
    ("expat families", "EXPAT_FAMILY"),
    ("expat family", "EXPAT_FAMILY"),
    ("expat_family", "EXPAT_FAMILY"),
    ("salaried customers", "SALARIED"),
    ("salaried customer", "SALARIED"),
    ("salaried", "SALARIED"),
    ("business customers", "BUSINESS"),
    ("business customer", "BUSINESS"),
    ("business", "BUSINESS"),
    ("elderly customers", "ELDERLY"),
    ("elderly customer", "ELDERLY"),
    ("elderly", "ELDERLY"),
    ("students", "STUDENT"),
    ("student", "STUDENT"),
    ("general customers", "GENERAL"),
    ("general customer", "GENERAL"),
    ("general", "GENERAL"),
]

_AGE_BAND_WORDS: list[tuple[str, str]] = [
    ("60+", "60+"),
    ("aged 60 or more", "60+"),
    ("60 or more", "60+"),
    ("46-59", "46-59"),
    ("36-45", "36-45"),
    ("26-35", "26-35"),
    ("18-25", "18-25"),
]


def _mask_quotes_and_parens(text: str) -> str:
    """Replace contents of double quotes and parentheses with spaces for top-level scanning."""
    out = list(text)
    in_quote = False
    escape = False
    paren_depth = 0
    for i, ch in enumerate(text):
        if escape:
            if in_quote or paren_depth > 0:
                out[i] = " "
            escape = False
            continue
        if ch == "\\" and in_quote:
            out[i] = " "
            escape = True
            continue
        if ch == '"':
            in_quote = not in_quote
            out[i] = " "
            continue
        if in_quote:
            out[i] = " "
            continue
        if ch == "(":
            paren_depth += 1
            out[i] = " "
            continue
        if ch == ")" and paren_depth > 0:
            paren_depth -= 1
            out[i] = " "
            continue
        if paren_depth > 0:
            out[i] = " "
    return "".join(out)


def _strip_outer_parens(text: str) -> str:
    s = text.strip()
    while s.startswith("(") and s.endswith(")"):
        depth = 0
        in_quote = False
        escape = False
        closes_at_end = True
        for i, ch in enumerate(s):
            if escape:
                escape = False
                continue
            if ch == "\\" and in_quote:
                escape = True
                continue
            if ch == '"':
                in_quote = not in_quote
                continue
            if in_quote:
                continue
            if ch == "(":
                depth += 1
            elif ch == ")":
                depth -= 1
                if depth == 0 and i < len(s) - 1:
                    closes_at_end = False
                    break
        if closes_at_end and depth == 0:
            s = s[1:-1].strip()
        else:
            break
    return s


def _extract_quoted_strings(text: str) -> list[str]:
    """Extract unescaped double-quoted strings in order."""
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


def _is_non_boolean_connector(masked_low: str, start: int, end: int, word: str) -> bool:
    """Return True if 'and'/'or' at [start:end] is part of a phrase rather than boolean join."""
    after = masked_low[end:].lstrip()
    before = masked_low[:start].rstrip()
    if word == "or" and (
        after.startswith("more")
        or after.startswith("less")
        or after.startswith("null")
        or after.startswith("logins")
        or after.startswith("transfers")
        or after.startswith("mfs")
        or after.startswith("card")
        or after.startswith("bill")
        or before.endswith("missing")
        or before.endswith("transfers")
        or before.endswith("logins")
    ):
        return True
    last_list_op = max(
        before.rfind("contains any of"),
        before.rfind("is one of"),
        before.rfind("is none of"),
    )
    if last_list_op != -1:
        segment = before[last_list_op:]
        if not re.search(
            r"\b(?:is equal|is not equal|equals|or more|or less|at least|no more|more than|less than|is missing)\b",
            segment,
        ):
            # If the text after this connector contains a comparison verb before any later clause,
            # then the list already ended and this connector starts a new boolean clause.
            has_later_verb = bool(
                re.search(
                    r"\b(?:is|equals|or more|or less|at least|no more|more than|less than|contains)\b",
                    after,
                )
            )
            if not has_later_verb:
                return True
    return False


def _parse_outcome_clause(outcome_text: str) -> tuple[dict[str, Any], bool]:
    """Parse decision, reason, freeze, and stop from outcome text."""
    low = _mask_quotes_and_parens(outcome_text).lower()

    decision = "APPROVE"
    if re.search(r"\bdecline\b", low):
        decision = "DECLINE"
    elif re.search(r"\bhold\b", low):
        decision = "HOLD"
    elif re.search(r"\bapprove\b", low):
        decision = "APPROVE"
    else:
        raise ValueError(f"Missing outcome decision in: {outcome_text}")

    reason = "NONE"
    for phrase, code in _OUTCOME_REASONS:
        if phrase in low:
            reason = code
            break

    freeze = decision == "DECLINE" and "freeze the account" in low

    if (
        "don't check any further rules" in low
        or "do not check any further rules" in low
        or "dont check any further rules" in low
    ):
        stop = True
    elif "keep checking the rest" in low or "keep checking further rules" in low:
        stop = False
    else:
        raise ValueError(f"Missing stop flag in: {outcome_text}")

    then: dict[str, Any] = {
        "decision": decision,
        "reason": reason,
        "freeze": freeze,
    }
    return then, stop


def _split_condition_and_outcome(text: str) -> tuple[str, str]:
    """Split a rule text into (condition_text, outcome_text)."""
    s = text.strip().rstrip(".")
    masked = _mask_quotes_and_parens(s)
    low = masked.lower()

    # Check if outcome is first: starts with Approve / Hold / Decline
    if re.match(r"^(approve|hold|decline)\b", low):
        stop_part = ""
        for m in re.finditer(r"\.\s+", masked):
            tail_low = low[m.end() :]
            if "check any further rules" in tail_low or "keep checking" in tail_low:
                stop_part = s[m.end() :]
                s = s[: m.start()].strip()
                masked = _mask_quotes_and_parens(s)
                low = masked.lower()
                break

        m_when = re.search(r"\b(whenever|when|if)\b", low)
        if not m_when:
            raise ValueError(f"Outcome-first rule missing when/if: {text}")
        outcome_head = s[: m_when.start()].strip().rstrip(",")
        cond_part = s[m_when.end() :].strip()

        if not stop_part:
            cond_masked = _mask_quotes_and_parens(cond_part).lower()
            m_stop = re.search(
                r",?\s*(?:and\s+)?(?:once that matches,\s*)?"
                r"(don't check any further rules|do not check any further rules|keep checking the rest)\.?$",
                cond_masked,
            )
            if m_stop:
                stop_part = cond_part[m_stop.start() :].strip().lstrip(",").strip()
                cond_part = cond_part[: m_stop.start()].strip()

        outcome_text = f"{outcome_head} {stop_part}".strip()
        return cond_part, outcome_text

    # Two-sentence rule: "<Condition sentence>. When/If that is true, <outcome>"
    for m_sent in re.finditer(r"\.\s+", masked):
        tail_low = low[m_sent.end() :]
        m_ref = re.match(
            r"^(?:when|if)\s+(?:that|this|all\s+of\s+(?:that|this))\s+(?:is\s+true|happens)\s*,\s*",
            tail_low,
        )
        if m_ref:
            cond_part = s[: m_sent.start()].strip()
            outcome_part = s[m_sent.end() + m_ref.end() :].strip()
            cond_part_masked = _mask_quotes_and_parens(cond_part).lower()
            m_look = re.match(
                r"^(?:look\s+for|find|match|flag)\s+(?:the\s+|any\s+)?"
                r"(?:transfers?|mfs\s+cash-?outs?|card\s+payments?|bill\s+payments?|payments?|transactions?|events?)\s+",
                cond_part_masked,
            )
            if m_look:
                rest = cond_part[m_look.end() :].strip()
                rest_masked = _mask_quotes_and_parens(rest).lower()
                m_where = re.search(r"\b(?:where|in\s+which)\b\s*", rest_masked)
                if m_where:
                    pre_where = rest[: m_where.start()].strip(" ,")
                    post_where = rest[m_where.end() :].strip()
                    cond_part = (
                        f"{pre_where} and {post_where}" if pre_where else post_where
                    )
                else:
                    cond_part = rest
            return cond_part, outcome_part

    # Outcome last: starts with If / When / Whenever
    m_lead = re.match(r"^(whenever|if|when)\b\s*", low)
    body = s[m_lead.end() :] if m_lead else s
    body_masked = _mask_quotes_and_parens(body).lower()

    m_then = re.search(r",\s*then\b\s*", body_masked)
    if m_then:
        return body[: m_then.start()].strip(), body[m_then.end() :].strip()

    m_out = re.search(
        r"(?:,|\.)\s+(?=(?:then\s+)?(?:approve|hold|decline)\b)",
        body_masked,
    )
    if m_out:
        return body[: m_out.start()].strip(), body[m_out.end() :].strip()

    raise ValueError(f"Could not split condition and outcome in: {text}")


def _split_top_level_delim(text: str, pattern: str) -> list[str]:
    """Split text by regex pattern matched only on unmasked top-level characters."""
    masked = _mask_quotes_and_parens(text)
    parts: list[str] = []
    last = 0
    for m in re.finditer(pattern, masked, flags=re.IGNORECASE):
        parts.append(text[last : m.start()].strip())
        last = m.end()
    parts.append(text[last:].strip())
    return [p for p in parts if p]


def _split_list_items(text: str) -> list[str]:
    """Split spoken list items in 'all of these: A, B, and C' or 'any one of these: (1) A; (2) B'."""
    masked = _mask_quotes_and_parens(text).lower()
    if ";" in masked:
        return [
            re.sub(r"^(?:and|or)\s+", "", p.strip(" ,;"), flags=re.IGNORECASE).strip()
            for p in _split_top_level_delim(text, r";")
            if p.strip(" ,;")
        ]
    depth = 0
    split_points: list[tuple[int, int]] = []
    for tok in re.finditer(r";|,|\b(?:both|either|and|or)\b", masked):
        w = tok.group(0)
        if w in ("both", "either"):
            depth += 1
        elif depth > 0 and w in ("and", "or"):
            if not _is_non_boolean_connector(masked, tok.start(), tok.end(), w):
                depth -= 1
        elif depth == 0:
            if w in (",", ";"):
                split_points.append((tok.start(), tok.end()))
            elif w in ("and", "or"):
                if _is_non_boolean_connector(masked, tok.start(), tok.end(), w):
                    continue
                if split_points and not masked[split_points[-1][1] : tok.start()].strip():
                    split_points[-1] = (split_points[-1][0], tok.end())
                else:
                    split_points.append((tok.start(), tok.end()))

    items: list[str] = []
    last = 0
    for start, end in split_points:
        item = text[last:start].strip(" ,;")
        if item:
            items.append(item)
        last = end
    tail = text[last:].strip(" ,;")
    if tail:
        items.append(tail)
    return items


def _parse_single_value(raw: str) -> Any:
    """Parse a single literal value from English text."""
    s = raw.strip().rstrip(".,;")
    low = s.lower()

    m_num_typed = re.match(r"^the number\s+(-?\d+)$", low)
    if m_num_typed:
        return int(m_num_typed.group(1))

    m_str_typed = re.match(r'^the string\s+"(.*)"$', s, flags=re.IGNORECASE)
    if m_str_typed:
        return m_str_typed.group(1)

    quoted = _extract_quoted_strings(s)
    if quoted and s.startswith('"') and s.endswith('"'):
        return quoted[0]

    if low == "true":
        return True
    if low == "false":
        return False
    if low == "null":
        return None
    if re.match(r"^-?\d+$", s):
        return int(s)

    for rail in ("NPSB", "BEFTN", "RTGS", "INTERNAL"):
        if low == rail.lower():
            return rail
    for mode in ("ONLINE", "POS"):
        if low == mode.lower():
            return mode
    if low in ("point of sale", "at a point of sale"):
        return "POS"
    for verdict in ("FRAUD", "LEGIT"):
        if low == verdict.lower():
            return verdict
    for phrase, seg in _SEGMENT_WORDS:
        if low == phrase:
            return seg
    for phrase, band in _AGE_BAND_WORDS:
        if low == phrase:
            return band
    for phrase, ev_t in _EVENT_TYPE_WORDS:
        if low == phrase or low == ev_t.lower():
            return ev_t
    if quoted:
        return quoted[0]
    return s


def _parse_value_list(raw: str) -> list[Any]:
    """Parse a spoken list of values (supporting empty list, quoted strings, numbers, enums)."""
    s = raw.strip().rstrip(".")
    low = s.lower()
    if "empty list" in low:
        return []
    s = re.sub(
        r"^(?:these|the following)\s*:\s*", "", s, flags=re.IGNORECASE
    ).strip()

    chunks = _split_top_level_delim(s, r",")
    items: list[str] = []
    for i, chunk in enumerate(chunks):
        c = chunk.strip()
        if not c:
            continue
        if i == len(chunks) - 1:
            c = re.sub(r"^(?:and|or)\s+", "", c, flags=re.IGNORECASE).strip()
            sub = _split_top_level_delim(c, r"\b(?:and|or)\b")
            items.extend(sub)
        else:
            items.append(c)
    return [_parse_single_value(it) for it in items if it]


def _extract_feature_or_fact(clause_text: str) -> str | None:
    """Identify the exact catalog fact or f.* feature keyword from a leaf phrase."""
    no_quotes = re.sub(r'"(?:\\.|[^"\\])*"', '""', clause_text).lower()

    # --- Built-in facts ---
    if (
        "available balance" in no_quotes
        or ("balance" in no_quotes and "account" in no_quotes and "before" in no_quotes)
        or "could still spend" in no_quotes
    ):
        return "account.balance"

    if (
        "percentage of" in no_quotes
        or "percent of" in no_quotes
        or "monthly average" in no_quotes
    ) and "amount" in no_quotes:
        return "txn.amount_pct_of_monthly_avg"

    if "hour" in no_quotes and (
        "dhaka" in no_quotes
        or "clock" in no_quotes
        or "happened" in no_quotes
        or "event" in no_quotes
    ):
        return "txn.hour"

    if (
        "whether the event was made in the customer's home" in no_quotes
        or "made in the customer's home" in no_quotes
        or "at home" in no_quotes
        or "geo is home" in no_quotes
        or "geo_is_home" in no_quotes
        or ("home city" in no_quotes and "whether" in no_quotes)
    ):
        return "txn.geo_is_home"

    if "confirmed" in no_quotes and "fraud" in no_quotes:
        return "counterparty.confirmed_fraud"

    if (
        "never paid before" in no_quotes
        or "payee is new" in no_quotes
        or "whether the payee is new" in no_quotes
        or "new payee" in no_quotes
    ) and "sum" not in no_quotes and "total" not in no_quotes:
        return "counterparty.is_new"

    if "days ago" in no_quotes and "first paid" in no_quotes:
        return "counterparty.first_seen_days"

    if (
        "beneficiary" in no_quotes
        and "minutes" in no_quotes
        and ("since" in no_quotes or "passed" in no_quotes)
    ):
        return "counterparty.mins_since_beneficiary_add"

    # --- f.* features ---
    # 1. mins_since_*
    if "sim" in no_quotes and (
        "swapped" in no_quotes or "sim swap" in no_quotes or "replaced" in no_quotes
    ):
        return "f.mins_since_sim_swap"
    if (
        "device change" in no_quotes
        or "changed device" in no_quotes
        or "moved the account from an old device" in no_quotes
    ) and ("minutes" in no_quotes or "ago" in no_quotes or "since" in no_quotes):
        return "f.mins_since_device_change"
    if (
        "password" in no_quotes
        and "reset" in no_quotes
        and ("minutes" in no_quotes or "ago" in no_quotes or "since" in no_quotes)
    ):
        return "f.mins_since_reset"
    if (
        ("failed to log in" in no_quotes or "failed login" in no_quotes)
        and (
            "latest" in no_quotes
            or "last" in no_quotes
            or "since" in no_quotes
            or "ago" in no_quotes
        )
        and "in the" not in no_quotes
        and "times" not in no_quotes
    ):
        return "f.mins_since_fail"
    if (
        "successful login" in no_quotes or "logged in successfully" in no_quotes
    ) and ("minutes" in no_quotes or "ago" in no_quotes or "since" in no_quotes):
        return "f.mins_since_login"
    if (
        ("outgoing payment" in no_quotes or "outgoing payments" in no_quotes)
        and (
            "latest" in no_quotes
            or "last" in no_quotes
            or "since" in no_quotes
            or "ago" in no_quotes
        )
        and "in the" not in no_quotes
    ):
        return "f.mins_since_out"

    # 2. f.last_* and f.new_device
    if "reset method" in no_quotes or (
        "method" in no_quotes
        and "password reset" in no_quotes
        and ("last" in no_quotes or "latest" in no_quotes)
    ):
        return "f.last_reset_method"
    if ("new device" in no_quotes or "device after" in no_quotes) and (
        "latest" in no_quotes or "last" in no_quotes or "device change" in no_quotes
    ):
        return "f.new_device"
    if "memo" in no_quotes and (
        "latest" in no_quotes or "last" in no_quotes or "earlier" in no_quotes
    ):
        if "cash-out" in no_quotes or "outgoing" in no_quotes:
            return "f.last_out_memo"
        if "transfer" in no_quotes:
            return "f.last_memo"

    # 3. Windowed features
    m_win = re.search(
        r"\b(?:in the\s+|last\s+|past\s+)(\d+)\s+minutes\b", no_quotes
    )
    win = int(m_win.group(1)) if m_win else None

    # Failed logins
    if ("failed to log in" in no_quotes or "failed login" in no_quotes) and win is not None:
        if (
            "same device" in no_quotes
            or "this device" in no_quotes
            or "on the device" in no_quotes
        ):
            if win == 30:
                return "f.dev_fail_30m"
        else:
            if win == 25:
                return "f.failed_25m"
            if win in (20, 30, 45, 60):
                return f"f.failed_logins_{win}m"
        return f"unknown.failed_logins_{win}m"

    # Distinct devices / people / agents / payers
    if "different" in no_quotes or "distinct" in no_quotes:
        if "agent" in no_quotes and win == 90:
            return "f.agents_90m"
        if re.search(r"\b(?:different|distinct)\s+(?:values of (?:event\.)?)?device", no_quotes) and win == 60:
            return "f.devices_60m"
        if re.search(r"\b(?:different|distinct)\s+(?:values of (?:event\.)?)?(?:customer|people|user)", no_quotes) and win == 60:
            return "f.dev_people_60m"
        if "device" in no_quotes and win == 60:
            return "f.devices_60m"
        if (
            "customer" in no_quotes or "people" in no_quotes or "users" in no_quotes
        ) and win == 60:
            return "f.dev_people_60m"
        if "account" in no_quotes or "sender" in no_quotes or "payer" in no_quotes:
            if win == 15:
                return "f.senders_15m"
            if win == 30:
                return "f.cp_senders_30m"
            if win == 60:
                if (
                    "also counts" in no_quotes
                    or "including this" in no_quotes
                    or "including the current" in no_quotes
                ):
                    return "f.senders_to_cp_60m"
                return "f.payers_60m"

    # Outgoing sums and counts (check BEFORE card/mfs/bill because outgoing mentions them in parens!)
    if "outgoing" in no_quotes or "card payments or bill payments" in no_quotes:
        if "sum" in no_quotes or "total" in no_quotes:
            if win == 30 and (
                "also counts" in no_quotes
                or "including this" in no_quotes
                or "including the current" in no_quotes
            ):
                return "f.out_sum_30m_inc"
            if win in (15, 30, 60, 90):
                return f"f.out_sum_{win}m"
            if win is not None:
                return f"unknown.out_sum_{win}m"
        else:
            if win == 60:
                return "f.out_cnt_60m"
            if win in (10, 15, 20, 25, 30):
                return f"f.out_count_{win}m"
            if win is not None:
                return f"unknown.out_count_{win}m"

    # Card features
    if (
        "card payment" in no_quotes
        or "card payments" in no_quotes
        or "same card" in no_quotes
    ) and win is not None:
        if "largest" in no_quotes or "maximum" in no_quotes or "max" in no_quotes:
            if win == 120:
                return "f.card_max_120m"
            if win == 30:
                return "f.card_max_30m"
        elif (
            "100" in no_quotes
            and ("at most" in no_quotes or "or less" in no_quotes)
            and win == 10
        ):
            return "f.small_card_10m"
        else:
            if win == 5:
                return "f.card_cnt_5m"
            if win == 10:
                return "f.card_count_10m"
            if win == 15:
                return "f.card_txn_15m"
            if win == 30:
                return "f.card_30m"

    # MFS cash-out features
    if ("mfs cash-out" in no_quotes or "cash-out" in no_quotes) and win is not None:
        if "10000" in no_quotes and "device" in no_quotes and win == 60:
            return "f.dev_big_60m"
        if (
            "largest" in no_quotes or "maximum" in no_quotes or "max" in no_quotes
        ) and win == 45:
            return "f.cash_max_45m"
        if win == 60 and (
            "same customer" in no_quotes
            or "this customer" in no_quotes
            or ("the customer" in no_quotes and "same account" not in no_quotes)
        ):
            return "f.cash_count_60m"
        if win == 10 and (
            "same account" in no_quotes or "this account" in no_quotes
        ):
            return "f.cashouts_10m"

    # Bill pay count
    if (
        "bill payment" in no_quotes or "bill payments" in no_quotes
    ) and win == 20:
        return "f.bills_20m"

    # Device big 60m
    if "10000" in no_quotes and "device" in no_quotes and win == 60:
        return "f.dev_big_60m"

    # Customer amount 60m (transfers or logins)
    if (
        "transfers or logins" in no_quotes
        or ("transfer" in no_quotes and "login" in no_quotes)
    ) and ("sum" in no_quotes or "total" in no_quotes) and win == 60:
        return "f.cust_amt_60m"

    # Transfer max 60m
    if (
        "largest" in no_quotes or "maximum" in no_quotes or "max" in no_quotes
    ) and "transfer" in no_quotes and win == 60:
        return "f.tr_max_60m"

    # Outgoing new payee sum 90m
    if (
        ("sum" in no_quotes or "total" in no_quotes)
        and "never paid before" in no_quotes
        and win == 90
    ):
        return "f.out_new_sum_90m"

    # --- event.* fields ---
    if "event type" in no_quotes:
        return "event.type"
    if "account age" in no_quotes:
        return "event.customer.account_age_days"
    if "last active" in no_quotes or "last activity" in no_quotes:
        return "event.customer.last_active_days"
    if "average monthly outgoing" in no_quotes or "monthly average outgoing" in no_quotes:
        return "event.customer.avg_monthly_out"
    if (
        "home city" in no_quotes
        or "home district" in no_quotes
        or "usual city" in no_quotes
        or "home geo" in no_quotes
    ):
        return "event.customer.home_geo"
    if "customer's segment" in no_quotes or "customer segment" in no_quotes:
        return "event.customer.segment"
    if "age band" in no_quotes:
        return "event.customer.age_band"
    if "customer id" in no_quotes or "customer's id" in no_quotes:
        return "event.customer.id"
    if (
        "merchant's category" in no_quotes
        or "merchant category" in no_quotes
        or "what the merchant sells" in no_quotes
    ):
        return "event.merchant.category"
    if "merchant's country" in no_quotes or "merchant country" in no_quotes:
        return "event.merchant.country"
    if "merchant id" in no_quotes or "the merchant" in no_quotes:
        return "event.merchant.id"
    if "entry mode" in no_quotes or "how the card was used" in no_quotes:
        return "event.entry_mode"
    if "biller category" in no_quotes or "kind of bill" in no_quotes:
        return "event.biller_category"
    if "payee's bank" in no_quotes or "payee bank" in no_quotes or "counterparty bank" in no_quotes:
        return "event.counterparty.bank"
    if "payee's name" in no_quotes or "payee name" in no_quotes or "counterparty name" in no_quotes:
        return "event.counterparty.name"
    if "payee's account" in no_quotes or "payee account" in no_quotes or "counterparty account" in no_quotes:
        return "event.counterparty.account_id"
    if "beneficiary's bank" in no_quotes or "beneficiary bank" in no_quotes or "saved payee's bank" in no_quotes:
        return "event.beneficiary.bank"
    if "beneficiary's name" in no_quotes or "beneficiary name" in no_quotes or "saved payee's name" in no_quotes:
        return "event.beneficiary.name"
    if "beneficiary's account" in no_quotes or "beneficiary account" in no_quotes or "saved payee" in no_quotes:
        return "event.beneficiary.account_id"
    if "source country" in no_quotes or "remittance came from" in no_quotes:
        return "event.source_country"
    if "salary source" in no_quotes or "who paid the salary" in no_quotes:
        return "event.source"
    if "reset method" in no_quotes or "how the password was reset" in no_quotes:
        return "event.method"
    if "old device" in no_quotes or "device before" in no_quotes:
        return "event.old_device_id"
    if "new device" in no_quotes or "device after" in no_quotes:
        return "event.new_device_id"
    if "rail" in no_quotes:
        return "event.rail"
    if "memo" in no_quotes:
        return "event.memo"
    if "agent" in no_quotes:
        return "event.agent_id"
    if "card" in no_quotes:
        return "event.card_id"
    if "device" in no_quotes:
        return "event.device_id"
    if (
        "city" in no_quotes
        or "district" in no_quotes
        or "place" in no_quotes
        or "location" in no_quotes
        or "geo" in no_quotes
    ):
        return "event.geo"
    if "amount" in no_quotes:
        return "event.amount"
    if "account id" in no_quotes or "account's id" in no_quotes:
        return "event.account_id"
    if "login worked" in no_quotes or "login succeeded" in no_quotes:
        return "event.success"
    if "verdict" in no_quotes:
        return "event.verdict"
    if "ref_seq" in no_quotes or "earlier event" in no_quotes:
        return "event.ref_seq"

    return None


def _parse_shorthand_leaf(clause: str) -> dict[str, Any] | None:
    """Handle natural-English enum/boolean shorthand leaves."""
    low = clause.strip().lower()

    if re.match(
        r"^(?:it(?:'s| is)\s+a\s+transfer\s+to\s+)?(?:a|the)\s+payee\s+(?:they|this customer|the customer)\s+ha(?:s|ve)\s+never\s+paid\s+before$",
        low,
    ) or re.match(
        r"^(?:the\s+)?payee\s+has\s+never\s+been\s+paid(?:\s+by\s+(?:this|the)\s+customer)?\s+before$",
        low,
    ) or re.match(r"^(?:the\s+)?payee\s+is\s+new$", low):
        return {"fact": "counterparty.is_new", "op": "eq", "value": True}

    if (
        "outside the customer's usual home" in low
        or "outside the customer's home" in low
    ):
        return {"fact": "txn.geo_is_home", "op": "eq", "value": False}

    if not re.search(r"\b(?:is\s+equal\s+to|equals|is\s+not\s+equal\s+to)\b", low) and (
        "took place in the customer's home" in low
        or "took place in the customer's usual" in low
        or re.search(
            r"^(?:the\s+event\s+)?(?:is|was)\s+(?:taking\s+place\s+)?in\s+the\s+customer's\s+(?:usual\s+)?home\s+city$",
            low,
        )
    ):
        return {"fact": "txn.geo_is_home", "op": "eq", "value": True}

    if (
        re.match(r"^(?:the\s+)?payee\s+is\s+(?:a\s+)?confirmed\s+fraudster$", low)
        or "analysts have confirmed this payee as a fraudster" in low
    ):
        return {"fact": "counterparty.confirmed_fraud", "op": "eq", "value": True}

    if re.match(
        r"^(?:(?:it(?:'s| is)|(?:the|this)\s+transfer\s+is)\s+sent\s+(?:by|via|over)|sent\s+(?:by|via|over)|over)\s+(npsb|beftn|rtgs|internal)$",
        low,
    ):
        rail = low.split()[-1].upper()
        return {"fact": "event.rail", "op": "eq", "value": rail}

    if re.match(
        r"^(?:the\s+customer\s+(?:is\s+(?:an?\s+)?|belongs\s+to\s+the\s+)|it(?:'s| is)\s+for\s+)"
        r"(elderly|student|salaried|business|general|expat family)(?:\s+(?:customers?|segment))?$",
        low,
    ):
        for phrase, seg in _SEGMENT_WORDS:
            if phrase in low:
                return {"fact": "event.customer.segment", "op": "eq", "value": seg}

    if re.match(r"^(?:the\s+customer\s+is\s+)?aged\s+60\s+or\s+more$", low):
        return {"fact": "event.customer.age_band", "op": "eq", "value": "60+"}

    if low in (
        "it is an online card payment",
        "it's an online card payment",
        "the card was used online",
    ):
        return {"fact": "event.entry_mode", "op": "eq", "value": "ONLINE"}
    if low in (
        "it is a pos card payment",
        "it's a pos card payment",
        "the card was used at a point of sale",
    ):
        return {"fact": "event.entry_mode", "op": "eq", "value": "POS"}

    if low in ("the login succeeded", "the login worked"):
        return {"fact": "event.success", "op": "eq", "value": True}
    if low in ("the login failed", "the login did not work"):
        return {"fact": "event.success", "op": "eq", "value": False}

    m_ev = re.match(
        r"^(?:it(?:'s| is)|this(?:\s+event)?\s+is)\s+(?:an?\s+)?(.+)$",
        low,
    )
    if m_ev:
        tail = m_ev.group(1).strip()
        for phrase, ev_t in _EVENT_TYPE_WORDS:
            if tail == phrase:
                return {"fact": "event.type", "op": "eq", "value": ev_t}

    return None


def _unknown_slug(phrase: str) -> str:
    cleaned = re.sub(r"[^a-z0-9]+", "_", phrase.lower()).strip("_")
    cleaned = re.sub(r"^(?:the|a|an)_", "", cleaned)
    cleaned = re.sub(r"_(?:is|are|was|were|has|have)$", "", cleaned)
    return f"unknown.{cleaned or 'unknown'}"


def _parse_leaf(clause: str) -> dict[str, Any]:
    """Parse a single comparison leaf into {fact, op, value}."""
    s = _strip_outer_parens(clause.strip(" ,."))
    shorthand = _parse_shorthand_leaf(s)
    if shorthand is not None:
        return shorthand

    masked = _mask_quotes_and_parens(s)
    low_masked = masked.lower()

    # 1. is_missing
    m = re.search(r"\bis\s+missing(?:\s+or\s+null)?\b", low_masked)
    if m:
        fact = _extract_feature_or_fact(s[: m.start()]) or _unknown_slug(s[: m.start()])
        return {"fact": fact, "op": "is_missing", "value": None}

    # 2. contains_any (NOTE: no trailing \s* so masked spaces of quoted strings are kept!)
    m = re.search(
        r"\bcontains\s+any\s+of\s+(?:these|the\s+following)(?:,\s*ignoring\s+case)?\s*:",
        low_masked,
    )
    if not m:
        m = re.search(r"\bcontains\s+any\s+of\s+an\s+empty\s+list.*", low_masked)
    if m:
        fact = _extract_feature_or_fact(s[: m.start()]) or _unknown_slug(s[: m.start()])
        vals = _parse_value_list(s[m.end() :])
        return {"fact": fact, "op": "contains_any", "value": [str(v) for v in vals]}

    # 3. in / not_in
    m = re.search(
        r"\bis\s+(one|none)\s+of\b(?:\s*(?:these|the\s+following)\s*:)?",
        low_masked,
    )
    if m:
        op = "in" if m.group(1) == "one" else "not_in"
        fact = _extract_feature_or_fact(s[: m.start()]) or _unknown_slug(s[: m.start()])
        vals = _parse_value_list(s[m.end() :])
        return {"fact": fact, "op": op, "value": vals}

    # 4. neq / eq
    m = re.search(
        r"\b(?:is\s+not\s+equal\s+to|is\s+something\s+other\s+than)\b",
        low_masked,
    )
    if m:
        fact = _extract_feature_or_fact(s[: m.start()]) or _unknown_slug(s[: m.start()])
        val = _parse_single_value(s[m.end() :])
        return {"fact": fact, "op": "neq", "value": val}

    m = re.search(r"\b(?:is\s+equal\s+to|equals)\b", low_masked)
    if m:
        fact = _extract_feature_or_fact(s[: m.start()]) or _unknown_slug(s[: m.start()])
        val = _parse_single_value(s[m.end() :])
        return {"fact": fact, "op": "eq", "value": val}

    # 5. Numeric boundary operators
    boundary_patterns: list[tuple[str, str]] = [
        (r"(-?\d+)(?:\s+(?:taka|minutes?|times?|days?))?(?:\s+ago)?\s+or\s+more\b", "gte"),
        (r"(-?\d+)(?:\s+(?:taka|minutes?|times?|days?))?(?:\s+ago)?\s+or\s+less\b", "lte"),
        (r"\bat\s+least\s+(-?\d+)\b", "gte"),
        (r"\bno\s+more\s+than\s+(-?\d+)\b", "lte"),
        (r"\bat\s+most\s+(-?\d+)\b", "lte"),
        (r"\bmore\s+than\s+(-?\d+)\b", "gt"),
        (r"\bless\s+than\s+(-?\d+)\b", "lt"),
    ]
    best_match: tuple[int, int, str, int] | None = None
    for pat, op in boundary_patterns:
        for m in re.finditer(pat, low_masked):
            num = int(m.group(1))
            if best_match is None or m.end() > best_match[0]:
                best_match = (m.end(), m.start(), op, num)
    if best_match is not None:
        _, m_start, op, num = best_match
        fact = _extract_feature_or_fact(s)
        if not fact:
            fact = _unknown_slug(s[:m_start])
        return {"fact": fact, "op": op, "value": num}

    # 6. Fallback simple 'is <val>'
    m = re.search(r"\bis\b", low_masked)
    if m:
        fact = _extract_feature_or_fact(s[: m.start()])
        if fact:
            val = _parse_single_value(s[m.end() :])
            return {"fact": fact, "op": "eq", "value": val}

    raise ValueError(f"Unable to parse condition leaf: {clause}")


def _split_conjunction_outside_either(text: str, word: str) -> list[str]:
    """Split on `word` ('and' or 'or') while tracking nested 'both'/'either' depth."""
    masked = _mask_quotes_and_parens(text).lower()
    depth = 0
    parts: list[str] = []
    last = 0
    for tok in re.finditer(r"\b(?:both|either|and|or)\b", masked):
        w = tok.group(0)
        if w in ("both", "either"):
            depth += 1
        elif depth == 0 and w == word:
            if _is_non_boolean_connector(masked, tok.start(), tok.end(), w):
                continue
            parts.append(text[last : tok.start()].strip(" ,"))
            last = tok.end()
        elif depth > 0 and w in ("and", "or"):
            if not _is_non_boolean_connector(masked, tok.start(), tok.end(), w):
                depth -= 1
    parts.append(text[last:].strip(" ,"))
    return [p for p in parts if p]


def _split_top_level_bool(text: str, word: str) -> list[str]:
    """Split on top-level 'and'/'or' outside quotes, parens, 'both...and', and 'either...or'."""
    masked = _mask_quotes_and_parens(text).lower()
    depth = 0
    parts: list[str] = []
    last = 0
    for tok in re.finditer(r"\b(?:both|either|and|or)\b", masked):
        w = tok.group(0)
        if w in ("both", "either"):
            depth += 1
        elif depth > 0 and w in ("and", "or"):
            if not _is_non_boolean_connector(masked, tok.start(), tok.end(), w):
                depth -= 1
        elif depth == 0 and w == word:
            if _is_non_boolean_connector(masked, tok.start(), tok.end(), w):
                continue
            parts.append(text[last : tok.start()].strip(" ,"))
            last = tok.end()
    parts.append(text[last:].strip(" ,"))
    return [p for p in parts if p]


def _parse_condition(text: str) -> dict[str, Any]:
    """Recursively parse an English condition expression into an AST dict."""
    s = _strip_outer_parens(text.strip(" ,.;"))
    s = re.sub(r"^\(\d+\)\s*", "", s).strip()
    low = _mask_quotes_and_parens(s).lower()

    # Empty groups
    if "empty list of conditions" in low:
        if low.startswith("any") or "always false" in low:
            return {"any": []}
        return {"all": []}

    # Spoken group headers
    m_all_hdr = re.match(
        r"^(?:all\s+of\s+(?:these|the\s+following)(?:\s+(?:are|is)\s+true)?|(?:two|three|four|five|\d+)\s+things(?:\s+(?:come|happen)\s+together)?)\s*:\s*",
        low,
    )
    if m_all_hdr:
        items = _split_list_items(s[m_all_hdr.end() :])
        return {"all": [_parse_condition(it) for it in items]}

    m_any_hdr = re.match(
        r"^(?:any\s+(?:one\s+)?of\s+(?:these|the\s+following)(?:\s+(?:is|are)\s+true)?)\s*:\s*",
        low,
    )
    if m_any_hdr:
        items = _split_list_items(s[m_any_hdr.end() :])
        return {"any": [_parse_condition(it) for it in items]}

    # Check top-level 'and on top of both of those'
    m_top = re.search(r",?\s+and\s+on\s+top\s+of\s+both\s+of\s+those\s+", low)
    if m_top:
        left_items = _split_top_level_bool(s[: m_top.start()], "and")
        right = _parse_condition(s[m_top.end() :])
        return {"all": [_parse_condition(it) for it in left_items] + [right]}

    # Top-level boolean splits BEFORE prefix wrappers ('both...' / 'either...' / 'not...')
    and_parts = _split_top_level_bool(s, "and")
    if len(and_parts) > 1:
        return {"all": [_parse_condition(p) for p in and_parts]}

    or_parts = _split_top_level_bool(s, "or")
    if len(or_parts) > 1:
        return {"any": [_parse_condition(p) for p in or_parts]}

    # Leading negation wrapping the expression
    m_not = re.match(r"^it\s+is\s+not\s+the\s+case\s+that\s+", low)
    if m_not:
        return {"not": _parse_condition(s[m_not.end() :].strip())}

    if low.startswith("both "):
        parts = _split_conjunction_outside_either(s[5:].strip(), "and")
        if len(parts) >= 2:
            return {"all": [_parse_condition(p) for p in parts]}

    if low.startswith("either "):
        parts = _split_conjunction_outside_either(s[7:].strip(), "or")
        if len(parts) >= 2:
            return {"any": [_parse_condition(p) for p in parts]}

    return _parse_leaf(s)


def compile_rule_deterministic(raw_rule: dict[str, Any]) -> CompiledRule:
    """Compile a single spoken-English rule into a CompiledRule deterministically."""
    cond_text, outcome_text = _split_condition_and_outcome(raw_rule["text"])
    when = _parse_condition(cond_text)
    then, stop = _parse_outcome_clause(outcome_text)
    return CompiledRule(
        id=raw_rule["id"],
        priority=raw_rule["priority"],
        enabled=raw_rule["enabled"],
        when=when,
        then=then,
        stop=stop,
    )


def compile_ruleset_deterministic(raw_ruleset: dict[str, Any]) -> CompiledRuleset:
    """Compile an entire raw ruleset deterministically."""
    compiled_rules: list[CompiledRule] = []
    for raw_rule in raw_ruleset["rules"]:
        compiled_rules.append(compile_rule_deterministic(raw_rule))
    default_obj = raw_ruleset["default"]
    return CompiledRuleset(
        version=raw_ruleset["version"],
        default_decision=default_obj["decision"],
        default_reason=default_obj["reason"],
        rules=compiled_rules,
    )
