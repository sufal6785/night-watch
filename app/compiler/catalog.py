"""Keyword catalog loader and lookup helpers."""

from __future__ import annotations

import json
from functools import lru_cache
from pathlib import Path
from typing import Any

_CATALOG_PATH = Path(__file__).with_name("catalog.json")


@lru_cache(maxsize=1)
def load_catalog() -> dict[str, Any]:
    """Load the immutable keyword catalog JSON."""
    with _CATALOG_PATH.open("r", encoding="utf-8") as f:
        return json.load(f)


@lru_cache(maxsize=1)
def get_feature_specs() -> dict[str, dict[str, Any]]:
    """Return mapping of f.* feature keyword -> feature definition dict."""
    return {item["keyword"]: item for item in load_catalog()["features"]}


@lru_cache(maxsize=1)
def get_builtin_fact_names() -> frozenset[str]:
    """Return set of all built-in fact keywords."""
    return frozenset(item["keyword"] for item in load_catalog()["builtin_facts"])


@lru_cache(maxsize=1)
def get_event_field_names() -> frozenset[str]:
    """Return set of all event.* field keywords."""
    return frozenset(item["keyword"] for item in load_catalog()["event_fields"])


@lru_cache(maxsize=1)
def get_all_fact_keywords() -> frozenset[str]:
    """Return all valid keywords that may appear in a condition leaf's fact."""
    return (
        get_event_field_names()
        | get_builtin_fact_names()
        | frozenset(get_feature_specs().keys())
    )


def is_echoable_fact(name: str) -> bool:
    """Return True iff name is a built-in fact or catalog f.* feature (never event.*)."""
    return name in get_builtin_fact_names() or name in get_feature_specs()
