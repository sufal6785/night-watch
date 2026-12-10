"""Table-driven feature computation from catalog.json."""

from __future__ import annotations

from typing import Any, Callable

from app.compiler.catalog import get_feature_specs
from app.facts import parse_dhaka_epoch
from app.validation import is_strict_int


def _get_field(event: dict[str, Any], dotted_path: str) -> Any:
    """Read a dotted field path from an event dict (without 'event.' prefix)."""
    cur: Any = event
    for part in dotted_path.split("."):
        if not isinstance(cur, dict) or part not in cur:
            return None
        cur = cur[part]
    return cur


def _same_typed_value(a: Any, b: Any) -> bool:
    """Strict equality treating bool != int."""
    return type(a) is type(b) and a == b


_FILTERS: dict[str, Callable[[dict[str, Any]], bool]] = {
    "counterparty_first_seen_missing": (
        lambda ev: _get_field(ev, "counterparty.first_seen") is None
    ),
    "login_failed": lambda ev: ev.get("success") is False,
    "login_success": lambda ev: ev.get("success") is True,
    "amount_lte_100": (
        lambda ev: is_strict_int(ev.get("amount")) and ev["amount"] <= 100
    ),
    "amount_gte_10000": (
        lambda ev: is_strict_int(ev.get("amount")) and ev["amount"] >= 10000
    ),
}


def compute_feature(
    name: str,
    event: dict[str, Any],
    history: list[dict[str, Any]],
) -> Any:
    """Compute a catalog f.* feature for the current event."""
    spec = get_feature_specs().get(name)
    if spec is None:
        return None

    key_path: str = spec["key"]
    key_val = _get_field(event, key_path)
    if key_val is None:
        return None

    allowed_types = set(spec["event_types"])
    window_minutes: int | None = spec["window_minutes"]
    include_current: bool = spec["include_current"]
    agg: str = spec["aggregate"]
    field_path: str | None = spec["field"]
    filter_name: str | None = spec["filter"]
    filter_fn = _FILTERS[filter_name] if filter_name is not None else None
    empty_value = spec["empty_value"]

    now_epoch = parse_dhaka_epoch(event["ts"])
    min_epoch = now_epoch - window_minutes * 60 if window_minutes is not None else None

    if agg in ("mins_since", "last"):
        for past in reversed(history):
            if past["type"] not in allowed_types:
                continue
            past_key = _get_field(past, key_path)
            if past_key is None or not _same_typed_value(past_key, key_val):
                continue
            if filter_fn is not None and not filter_fn(past):
                continue
            if agg == "mins_since":
                return (now_epoch - parse_dhaka_epoch(past["ts"])) // 60
            # agg == "last": take the single latest earlier matching event
            assert field_path is not None
            return _get_field(past, field_path)
        return empty_value

    candidates: list[dict[str, Any]] = []
    for past in history:
        if past["type"] not in allowed_types:
            continue
        past_key = _get_field(past, key_path)
        if past_key is None or not _same_typed_value(past_key, key_val):
            continue
        if min_epoch is not None:
            past_epoch = parse_dhaka_epoch(past["ts"])
            if past_epoch < min_epoch or past_epoch > now_epoch:
                continue
        if filter_fn is not None and not filter_fn(past):
            continue
        candidates.append(past)

    if include_current and event["type"] in allowed_types:
        if filter_fn is None or filter_fn(event):
            candidates.append(event)

    if agg == "count":
        return len(candidates)

    if agg == "sum":
        assert field_path is not None
        total = 0
        for ev in candidates:
            val = _get_field(ev, field_path)
            if is_strict_int(val):
                total += val
        return total

    if agg == "max":
        assert field_path is not None
        vals = [
            val
            for ev in candidates
            if is_strict_int(val := _get_field(ev, field_path))
        ]
        return max(vals) if vals else empty_value

    if agg == "distinct":
        assert field_path is not None
        seen: set[tuple[str, Any]] = set()
        for ev in candidates:
            val = _get_field(ev, field_path)
            if val is not None:
                seen.add((type(val).__name__, val))
        return len(seen)

    return empty_value
