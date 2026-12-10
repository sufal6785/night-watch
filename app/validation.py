"""Hand-rolled strict JSON parsing and event schema validation."""

from __future__ import annotations

import json
import re
from datetime import datetime
from typing import Any

EVENT_TYPES = frozenset(
    {
        "SESSION_START",
        "SESSION_END",
        "RULES_UPDATE",
        "SIM_SWAP",
        "LOGIN",
        "DEVICE_CHANGE",
        "PASSWORD_RESET",
        "BENEFICIARY_ADD",
        "TRANSFER",
        "MFS_CASHOUT",
        "CARD_TXN",
        "BILL_PAY",
        "SALARY_CREDIT",
        "REMITTANCE_IN",
        "ANALYST_VERDICT",
    }
)

MONEY_IN_TYPES = frozenset({"SALARY_CREDIT", "REMITTANCE_IN"})
MONEY_OUT_TYPES = frozenset({"TRANSFER", "MFS_CASHOUT", "CARD_TXN", "BILL_PAY"})
MONEY_TYPES = MONEY_IN_TYPES | MONEY_OUT_TYPES

RAILS = frozenset({"NPSB", "BEFTN", "RTGS", "INTERNAL"})
ENTRY_MODES = frozenset({"ONLINE", "POS"})
VERDICTS = frozenset({"FRAUD", "LEGIT"})
SEGMENTS = frozenset(
    {"STUDENT", "SALARIED", "BUSINESS", "ELDERLY", "EXPAT_FAMILY", "GENERAL"}
)
AGE_BANDS = frozenset({"18-25", "26-35", "36-45", "46-59", "60+"})
DECISIONS = frozenset({"APPROVE", "HOLD", "DECLINE"})

REASONS = frozenset(
    {
        "ACCOUNT_TAKEOVER",
        "MULE_ACTIVITY",
        "SOCIAL_ENGINEERING_SCAM",
        "CARD_TESTING",
        "DORMANT_REACTIVATION",
        "NONE",
    }
)

ENVELOPE_FIELDS = ("session_id", "seq", "type", "ts", "received_at")

TYPE_REQUIRED_FIELDS: dict[str, tuple[str, ...]] = {
    "SESSION_START": ("config",),
    "SESSION_END": (),
    "RULES_UPDATE": ("rules",),
    "SIM_SWAP": ("customer",),
    "LOGIN": ("customer", "device_id", "geo", "success"),
    "DEVICE_CHANGE": ("customer", "old_device_id", "new_device_id"),
    "PASSWORD_RESET": ("customer", "device_id", "method"),
    "BENEFICIARY_ADD": ("customer", "beneficiary"),
    "TRANSFER": (
        "customer",
        "account_id",
        "amount",
        "rail",
        "device_id",
        "geo",
        "counterparty",
    ),
    "MFS_CASHOUT": ("customer", "account_id", "amount", "agent_id", "geo"),
    "CARD_TXN": (
        "customer",
        "account_id",
        "amount",
        "card_id",
        "merchant",
        "entry_mode",
    ),
    "BILL_PAY": ("customer", "account_id", "amount", "biller_category"),
    "SALARY_CREDIT": ("customer", "account_id", "amount", "source"),
    "REMITTANCE_IN": ("customer", "account_id", "amount", "source_country"),
    "ANALYST_VERDICT": ("ref_seq", "verdict"),
}

CUSTOMER_FIELDS = (
    "id",
    "segment",
    "age_band",
    "account_age_days",
    "last_active_days",
    "avg_monthly_out",
    "home_geo",
)

BENEFICIARY_FIELDS = ("account_id", "bank", "name")
MERCHANT_FIELDS = ("id", "category", "country")
COUNTERPARTY_NONNULL_FIELDS = ("account_id", "bank", "name")
CONFIG_FIELDS = (
    "night_start",
    "night_end",
    "hold_capacity_per_hour",
    "gap_timeout_ms",
    "accounts",
    "rules",
)
RULESET_FIELDS = ("version", "default", "rules")

_TS_RE = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}\+06:00$")
_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")


class ValidationError(Exception):
    """Structured API validation error."""

    def __init__(self, status: int, code: str) -> None:
        super().__init__(code)
        self.status = status
        self.code = code


def _reject_constant(value: str) -> Any:
    """Reject NaN, Infinity, and -Infinity in JSON payloads."""
    raise ValueError(f"Invalid JSON constant: {value}")


def is_strict_int(value: Any) -> bool:
    """Return True iff value is an integer and not a bool."""
    return isinstance(value, int) and not isinstance(value, bool)


def is_valid_dhaka_ts(value: Any) -> bool:
    """Validate YYYY-MM-DDTHH:MM:SS+06:00 and real calendar date/time."""
    if not isinstance(value, str) or not _TS_RE.match(value):
        return False
    try:
        datetime.strptime(value[:19], "%Y-%m-%dT%H:%M:%S")
        return True
    except ValueError:
        return False


def is_valid_date(value: Any) -> bool:
    """Validate YYYY-MM-DD and real calendar date."""
    if not isinstance(value, str) or not _DATE_RE.match(value):
        return False
    try:
        datetime.strptime(value, "%Y-%m-%d")
        return True
    except ValueError:
        return False


def parse_json_object(raw_body: bytes) -> dict[str, Any]:
    """Parse raw request body as a strict JSON object."""
    try:
        text = raw_body.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise ValidationError(400, "MALFORMED_JSON") from exc

    try:
        data = json.loads(text, parse_constant=_reject_constant)
    except (ValueError, TypeError) as exc:
        raise ValidationError(400, "MALFORMED_JSON") from exc

    if not isinstance(data, dict):
        raise ValidationError(400, "MALFORMED_JSON")
    return data


def _require_fields(obj: dict[str, Any], fields: tuple[str, ...]) -> None:
    """Ensure every field in fields is present and not None."""
    for field in fields:
        if field not in obj or obj[field] is None:
            raise ValidationError(400, "MISSING_FIELD")


def _validate_ruleset_missing(rules_obj: Any) -> None:
    """Check required non-null keys on a ruleset dict if it is a dict."""
    if not isinstance(rules_obj, dict):
        return
    _require_fields(rules_obj, RULESET_FIELDS)
    default_obj = rules_obj["default"]
    if isinstance(default_obj, dict):
        _require_fields(default_obj, ("decision", "reason"))
    rules_list = rules_obj["rules"]
    if isinstance(rules_list, list):
        for rule in rules_list:
            if isinstance(rule, dict):
                _require_fields(rule, ("id", "priority", "enabled", "text"))


def _validate_ruleset_types(rules_obj: Any) -> None:
    """Validate types/values of a ruleset object."""
    if not isinstance(rules_obj, dict):
        raise ValidationError(400, "INVALID_FIELD")
    if not isinstance(rules_obj["version"], str):
        raise ValidationError(400, "INVALID_FIELD")
    default_obj = rules_obj["default"]
    if not isinstance(default_obj, dict):
        raise ValidationError(400, "INVALID_FIELD")
    if default_obj["decision"] not in DECISIONS:
        raise ValidationError(400, "INVALID_FIELD")
    if not isinstance(default_obj["reason"], str) or default_obj["reason"] not in REASONS:
        raise ValidationError(400, "INVALID_FIELD")
    rules_list = rules_obj["rules"]
    if not isinstance(rules_list, list):
        raise ValidationError(400, "INVALID_FIELD")
    for rule in rules_list:
        if not isinstance(rule, dict):
            raise ValidationError(400, "INVALID_FIELD")
        if not isinstance(rule["id"], str) or not rule["id"]:
            raise ValidationError(400, "INVALID_FIELD")
        if not is_strict_int(rule["priority"]):
            raise ValidationError(400, "INVALID_FIELD")
        if not isinstance(rule["enabled"], bool):
            raise ValidationError(400, "INVALID_FIELD")
        if not isinstance(rule["text"], str):
            raise ValidationError(400, "INVALID_FIELD")


def _validate_customer(customer: Any) -> None:
    """Validate customer block types and enum values."""
    if not isinstance(customer, dict):
        raise ValidationError(400, "INVALID_FIELD")
    if not isinstance(customer["id"], str) or not customer["id"]:
        raise ValidationError(400, "INVALID_FIELD")
    if not isinstance(customer["segment"], str) or customer["segment"] not in SEGMENTS:
        raise ValidationError(400, "INVALID_FIELD")
    if not isinstance(customer["age_band"], str) or customer["age_band"] not in AGE_BANDS:
        raise ValidationError(400, "INVALID_FIELD")
    for int_field in ("account_age_days", "last_active_days", "avg_monthly_out"):
        if not is_strict_int(customer[int_field]) or customer[int_field] < 0:
            raise ValidationError(400, "INVALID_FIELD")
    if not isinstance(customer["home_geo"], str):
        raise ValidationError(400, "INVALID_FIELD")


def _validate_config(config: Any) -> None:
    """Validate SESSION_START config block types and values."""
    if not isinstance(config, dict):
        raise ValidationError(400, "INVALID_FIELD")
    if not is_valid_dhaka_ts(config["night_start"]) or not is_valid_dhaka_ts(
        config["night_end"]
    ):
        raise ValidationError(400, "INVALID_FIELD")
    if not is_strict_int(config["hold_capacity_per_hour"]) or config["hold_capacity_per_hour"] < 0:
        raise ValidationError(400, "INVALID_FIELD")
    if not is_strict_int(config["gap_timeout_ms"]) or config["gap_timeout_ms"] < 0:
        raise ValidationError(400, "INVALID_FIELD")
    accounts = config["accounts"]
    if not isinstance(accounts, list):
        raise ValidationError(400, "INVALID_FIELD")
    for acc in accounts:
        if not isinstance(acc, dict):
            raise ValidationError(400, "INVALID_FIELD")
        if not isinstance(acc["account_id"], str) or not acc["account_id"]:
            raise ValidationError(400, "INVALID_FIELD")
        if not isinstance(acc["customer_id"], str) or not acc["customer_id"]:
            raise ValidationError(400, "INVALID_FIELD")
        if not is_strict_int(acc["balance"]):
            raise ValidationError(400, "INVALID_FIELD")
    _validate_ruleset_types(config["rules"])


def validate_event_shape(event: dict[str, Any]) -> None:
    """Validate event type, required fields, and field types/values."""
    # 1. type present and known
    if "type" not in event or event["type"] is None:
        raise ValidationError(400, "MISSING_FIELD")
    ev_type = event["type"]
    if not isinstance(ev_type, str) or ev_type not in EVENT_TYPES:
        raise ValidationError(400, "UNKNOWN_TYPE")

    # 2. required fields present and non-null
    _require_fields(event, ENVELOPE_FIELDS)
    req_fields = TYPE_REQUIRED_FIELDS[ev_type]
    _require_fields(event, req_fields)

    if "customer" in req_fields and isinstance(event["customer"], dict):
        _require_fields(event["customer"], CUSTOMER_FIELDS)
    if ev_type == "BENEFICIARY_ADD" and isinstance(event["beneficiary"], dict):
        _require_fields(event["beneficiary"], BENEFICIARY_FIELDS)
    if ev_type == "CARD_TXN" and isinstance(event["merchant"], dict):
        _require_fields(event["merchant"], MERCHANT_FIELDS)
    if ev_type == "TRANSFER" and isinstance(event["counterparty"], dict):
        _require_fields(event["counterparty"], COUNTERPARTY_NONNULL_FIELDS)
        if "first_seen" not in event["counterparty"]:
            raise ValidationError(400, "MISSING_FIELD")
    if ev_type == "SESSION_START" and isinstance(event["config"], dict):
        cfg = event["config"]
        _require_fields(cfg, CONFIG_FIELDS)
        if isinstance(cfg["accounts"], list):
            for acc in cfg["accounts"]:
                if isinstance(acc, dict):
                    _require_fields(acc, ("account_id", "customer_id", "balance"))
        _validate_ruleset_missing(cfg["rules"])
    if ev_type == "RULES_UPDATE":
        _validate_ruleset_missing(event["rules"])

    # 3. types and values
    if not isinstance(event["session_id"], str) or not event["session_id"]:
        raise ValidationError(400, "INVALID_FIELD")
    if not is_strict_int(event["seq"]) or event["seq"] < 1:
        raise ValidationError(400, "INVALID_FIELD")
    if not is_valid_dhaka_ts(event["ts"]) or not is_valid_dhaka_ts(event["received_at"]):
        raise ValidationError(400, "INVALID_FIELD")

    if "customer" in req_fields:
        _validate_customer(event["customer"])

    if "account_id" in req_fields:
        if not isinstance(event["account_id"], str):
            raise ValidationError(400, "INVALID_FIELD")
    if "amount" in req_fields:
        if not is_strict_int(event["amount"]) or event["amount"] <= 0:
            raise ValidationError(400, "INVALID_FIELD")

    for str_field in (
        "device_id",
        "geo",
        "old_device_id",
        "new_device_id",
        "method",
        "agent_id",
        "card_id",
        "biller_category",
        "source",
        "source_country",
    ):
        if str_field in req_fields and not isinstance(event[str_field], str):
            raise ValidationError(400, "INVALID_FIELD")

    if ev_type in ("TRANSFER", "MFS_CASHOUT"):
        memo = event.get("memo")
        if memo is not None and not isinstance(memo, str):
            raise ValidationError(400, "INVALID_FIELD")

    if ev_type == "LOGIN":
        if not isinstance(event["success"], bool):
            raise ValidationError(400, "INVALID_FIELD")
    elif ev_type == "BENEFICIARY_ADD":
        ben = event["beneficiary"]
        if not isinstance(ben, dict) or any(
            not isinstance(ben[k], str) for k in BENEFICIARY_FIELDS
        ):
            raise ValidationError(400, "INVALID_FIELD")
    elif ev_type == "TRANSFER":
        if not isinstance(event["rail"], str) or event["rail"] not in RAILS:
            raise ValidationError(400, "INVALID_FIELD")
        cp = event["counterparty"]
        if not isinstance(cp, dict):
            raise ValidationError(400, "INVALID_FIELD")
        if any(not isinstance(cp[k], str) for k in COUNTERPARTY_NONNULL_FIELDS):
            raise ValidationError(400, "INVALID_FIELD")
        if cp["first_seen"] is not None and not is_valid_date(cp["first_seen"]):
            raise ValidationError(400, "INVALID_FIELD")
    elif ev_type == "CARD_TXN":
        if not isinstance(event["entry_mode"], str) or event["entry_mode"] not in ENTRY_MODES:
            raise ValidationError(400, "INVALID_FIELD")
        merch = event["merchant"]
        if not isinstance(merch, dict) or any(
            not isinstance(merch[k], str) for k in MERCHANT_FIELDS
        ):
            raise ValidationError(400, "INVALID_FIELD")
    elif ev_type == "ANALYST_VERDICT":
        if not is_strict_int(event["ref_seq"]) or event["ref_seq"] < 1:
            raise ValidationError(400, "INVALID_FIELD")
        if not isinstance(event["verdict"], str) or event["verdict"] not in VERDICTS:
            raise ValidationError(400, "INVALID_FIELD")
    elif ev_type == "SESSION_START":
        _validate_config(event["config"])
    elif ev_type == "RULES_UPDATE":
        _validate_ruleset_types(event["rules"])


def validate_session_and_accounts(
    event: dict[str, Any], known_accounts: set[str] | None
) -> None:
    """Check UNKNOWN_SESSION and UNKNOWN_ACCOUNT after shape validation."""
    ev_type = event["type"]
    if known_accounts is None:
        if ev_type != "SESSION_START":
            raise ValidationError(400, "UNKNOWN_SESSION")
        return

    if ev_type in MONEY_TYPES:
        if event["account_id"] not in known_accounts:
            raise ValidationError(400, "UNKNOWN_ACCOUNT")
        if ev_type == "TRANSFER" and event["rail"] == "INTERNAL":
            if event["counterparty"]["account_id"] not in known_accounts:
                raise ValidationError(400, "UNKNOWN_ACCOUNT")
