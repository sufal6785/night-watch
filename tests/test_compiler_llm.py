"""Tests for rule linter, LLM compiler layer, cache, single-flight, retry, and budget fallback."""

from __future__ import annotations

import asyncio
import json

import httpx
import pytest

from app.compiler.deterministic import compile_rule_deterministic
from app.compiler.lint import lint_compiled_rule
from app.compiler.llm import (
    CompilationFailedError,
    LLMProvider,
    RuleCompiler,
    build_system_prompt,
)
from app.engine import CompiledRule
from tests.test_compiler_deterministic import GOLDEN_CASES


def test_lint_accepts_all_golden_cases() -> None:
    for idx, (text, _, _, _) in enumerate(GOLDEN_CASES, start=1):
        rule = compile_rule_deterministic(
            {"id": f"G-{idx:02d}", "priority": idx, "enabled": True, "text": text}
        )
        errors = lint_compiled_rule(text, rule)
        assert errors == [], f"Golden case {idx} failed lint: {errors}"


def test_lint_catches_semantic_mismatches() -> None:
    text = (
        'If the amount is 50000 Taka or more and the memo contains any of these, '
        'ignoring case: "bonus", then decline it as an account takeover, '
        "freeze the account, and don't check any further rules."
    )
    bad = CompiledRule(
        id="R-BAD",
        priority=1,
        enabled=True,
        when={
            "all": [
                {"fact": "event.amount", "op": "gt", "value": 40000},  # wrong op & value
                {"fact": "event.memo", "op": "contains_any", "value": []},  # missing "bonus"
                {"fact": "f.nonexistent_99m", "op": "gte", "value": 1},  # unknown keyword
            ]
        },
        then={"decision": "HOLD", "reason": "MULE_ACTIVITY", "freeze": True},  # freeze on HOLD!
        stop=False,
    )
    errs = lint_compiled_rule(text, bad)
    assert len(errs) >= 4


def test_system_prompt_contains_catalog_and_night0() -> None:
    prompt = build_system_prompt()
    assert "f.mins_since_sim_swap" in prompt
    assert "counterparty.is_new" in prompt
    assert "R-ATO" not in prompt  # Night 0 texts/ASTs present, no invented IDs needed
    assert "50000" in prompt


@pytest.mark.anyio
async def test_llm_retry_on_lint_failure_then_provider_failover() -> None:
    calls: list[tuple[str, int]] = []

    async def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        model = body["model"]
        calls.append((model, len(body["messages"])))

        if model == "provider-1":
            # First call: wrong operator (gt instead of gte) -> lint catches it!
            # Second call (retry with errors): still fails lint -> failover to provider-2
            return httpx.Response(
                200,
                json={
                    "choices": [
                        {
                            "message": {
                                "content": json.dumps(
                                    {
                                        "when": {"fact": "event.amount", "op": "gt", "value": 5000},
                                        "then": {"decision": "HOLD", "reason": "ACCOUNT_TAKEOVER", "freeze": False},
                                        "stop": False,
                                    }
                                )
                            }
                        }
                    ]
                },
            )
        # provider-2 succeeds cleanly
        return httpx.Response(
            200,
            json={
                "choices": [
                    {
                        "message": {
                            "content": json.dumps(
                                {
                                    "when": {"fact": "event.amount", "op": "gte", "value": 5000},
                                    "then": {"decision": "HOLD", "reason": "ACCOUNT_TAKEOVER", "freeze": False},
                                    "stop": False,
                                }
                            )
                        }
                    }
                ]
            },
        )

    transport = httpx.MockTransport(handler)
    async with httpx.AsyncClient(transport=transport) as client:
        compiler = RuleCompiler(
            providers=[
                LLMProvider("https://p1.example/v1", "provider-1", "k1"),
                LLMProvider("https://p2.example/v1", "provider-2", "k2"),
            ],
            http_client=client,
            prefer_deterministic=False,
        )
        ruleset = await compiler.compile_ruleset(
            {
                "version": "R-1",
                "default": {"decision": "APPROVE", "reason": "NONE"},
                "rules": [
                    {
                        "id": "R-TEST",
                        "priority": 10,
                        "enabled": True,
                        "text": "If the amount is 5000 Taka or more, then hold it as an account takeover, and keep checking the rest.",
                    }
                ],
            }
        )
    assert len(ruleset.rules) == 1
    assert ruleset.rules[0].id == "R-TEST"
    assert ruleset.rules[0].when == {"fact": "event.amount", "op": "gte", "value": 5000}
    # provider-1 called twice (initial + 1 lint retry), then provider-2 called once
    assert calls == [("provider-1", 2), ("provider-1", 4), ("provider-2", 2)]


@pytest.mark.anyio
async def test_llm_single_flight_and_cache() -> None:
    call_count = 0

    async def handler(_request: httpx.Request) -> httpx.Response:
        nonlocal call_count
        call_count += 1
        await asyncio.sleep(0.05)
        return httpx.Response(
            200,
            json={
                "choices": [
                    {
                        "message": {
                            "content": json.dumps(
                                {
                                    "when": {"fact": "event.amount", "op": "gte", "value": 1000},
                                    "then": {"decision": "HOLD", "reason": "ACCOUNT_TAKEOVER", "freeze": False},
                                    "stop": False,
                                }
                            )
                        }
                    }
                ]
            },
        )

    transport = httpx.MockTransport(handler)
    text = "If the amount is 1000 Taka or more, then hold it as an account takeover, and keep checking the rest."
    async with httpx.AsyncClient(transport=transport) as client:
        compiler = RuleCompiler(
            providers=[LLMProvider("https://p1.example/v1", "m1", "k1")],
            http_client=client,
            prefer_deterministic=False,
        )
        r1, r2 = await asyncio.gather(
            compiler.compile_ruleset(
                {
                    "version": "R-1",
                    "default": {"decision": "APPROVE", "reason": "NONE"},
                    "rules": [{"id": "A", "priority": 1, "enabled": True, "text": text}],
                }
            ),
            compiler.compile_ruleset(
                {
                    "version": "R-2",
                    "default": {"decision": "APPROVE", "reason": "NONE"},
                    "rules": [{"id": "B", "priority": 2, "enabled": True, "text": text}],
                }
            ),
        )
        assert call_count == 1
        assert r1.rules[0].id == "A"
        assert r2.rules[0].id == "B"


@pytest.mark.anyio
async def test_budget_exhaustion_falls_back_to_deterministic() -> None:
    async def slow_handler(_request: httpx.Request) -> httpx.Response:
        await asyncio.sleep(2.0)
        return httpx.Response(500)

    transport = httpx.MockTransport(slow_handler)
    async with httpx.AsyncClient(transport=transport) as client:
        compiler = RuleCompiler(
            providers=[LLMProvider("https://slow.example/v1", "m1", "k1")],
            http_client=client,
            per_call_timeout_s=0.1,
            total_budget_s=0.6,
        )
        ruleset = await compiler.compile_ruleset(
            {
                "version": "R-1",
                "default": {"decision": "APPROVE", "reason": "NONE"},
                "rules": [
                    {
                        "id": "R-FAST",
                        "priority": 1,
                        "enabled": True,
                        "text": "If the amount is 5000 Taka or more, then hold it as an account takeover, and keep checking the rest.",
                    }
                ],
            }
        )
    assert ruleset.rules[0].when == {"fact": "event.amount", "op": "gte", "value": 5000}


@pytest.mark.anyio
async def test_best_effort_skips_bad_rule_unless_all_fail() -> None:
    compiler = RuleCompiler(providers=[])
    # Mixed ruleset: 1 good rule + 1 unparseable -> best-effort keeps the good rule
    rs = await compiler.compile_ruleset(
        {
            "version": "R-1",
            "default": {"decision": "APPROVE", "reason": "NONE"},
            "rules": [
                {"id": "R-BAD", "priority": 1, "enabled": True, "text": "gibberish"},
                {
                    "id": "R-OK",
                    "priority": 2,
                    "enabled": True,
                    "text": "If the amount is 5000 Taka or more, then hold it as an account takeover, and keep checking the rest.",
                },
            ],
        }
    )
    assert [r.id for r in rs.rules] == ["R-OK"]

    # Non-empty ruleset where ALL rules fail -> CompilationFailedError (422)
    with pytest.raises(CompilationFailedError):
        await compiler.compile_ruleset(
            {
                "version": "R-1",
                "default": {"decision": "APPROVE", "reason": "NONE"},
                "rules": [{"id": "R-BAD", "priority": 1, "enabled": True, "text": "gibberish"}],
            }
        )


@pytest.mark.anyio
async def test_llm_json_schema_400_falls_back_to_json_object_and_strips_fences() -> None:
    async def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        if body["response_format"]["type"] == "json_schema":
            return httpx.Response(400, json={"error": "json_schema unsupported"})
        return httpx.Response(
            200,
            json={
                "choices": [
                    {
                        "message": {
                            "content": '```json\n{"when": {"fact": "event.amount", "op": "gte", "value": 500}, "then": {"decision": "HOLD", "reason": "ACCOUNT_TAKEOVER", "freeze": false}, "stop": false}\n```'
                        }
                    }
                ]
            },
        )

    transport = httpx.MockTransport(handler)
    async with httpx.AsyncClient(transport=transport) as client:
        compiler = RuleCompiler(
            providers=[LLMProvider("https://compat.example/v1", "m1", "k1")],
            http_client=client,
            prefer_deterministic=False,
        )
        rs = await compiler.compile_ruleset(
            {
                "version": "R-1",
                "default": {"decision": "APPROVE", "reason": "NONE"},
                "rules": [
                    {
                        "id": "R-FENCE",
                        "priority": 1,
                        "enabled": True,
                        "text": "If the amount is 500 Taka or more, then hold it as an account takeover, and keep checking the rest.",
                    }
                ],
            }
        )
    assert rs.rules[0].when == {"fact": "event.amount", "op": "gte", "value": 500}


@pytest.mark.anyio
async def test_llm_passes_reasoning_effort_and_additional_properties() -> None:
    captured: dict = {}

    async def handler(request: httpx.Request) -> httpx.Response:
        captured.update(json.loads(request.content.decode("utf-8")))
        return httpx.Response(
            200,
            json={
                "choices": [
                    {
                        "message": {
                            "content": json.dumps(
                                {
                                    "when": {"fact": "event.amount", "op": "gte", "value": 500},
                                    "then": {"decision": "HOLD", "reason": "ACCOUNT_TAKEOVER", "freeze": False},
                                    "stop": False,
                                }
                            )
                        }
                    }
                ]
            },
        )

    transport = httpx.MockTransport(handler)
    async with httpx.AsyncClient(transport=transport) as client:
        compiler = RuleCompiler(
            providers=[
                LLMProvider(
                    "https://compat.example/v1",
                    "m1",
                    "k1",
                    reasoning_effort="low",
                )
            ],
            http_client=client,
            prefer_deterministic=False,
        )
        await compiler.compile_ruleset(
            {
                "version": "R-1",
                "default": {"decision": "APPROVE", "reason": "NONE"},
                "rules": [
                    {
                        "id": "R-EFF",
                        "priority": 1,
                        "enabled": True,
                        "text": "If the amount is 500 Taka or more, then hold it as an account takeover, and keep checking the rest.",
                    }
                ],
            }
        )
    assert captured["reasoning_effort"] == "low"
    assert (
        captured["response_format"]["json_schema"]["schema"]["properties"]["when"][
            "additionalProperties"
        ]
        is True
    )


@pytest.mark.anyio
async def test_deterministic_first_skips_llm_when_clean_and_falls_back_when_uncertain() -> None:
    calls = 0

    async def handler(_request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        return httpx.Response(
            200,
            json={
                "choices": [
                    {
                        "message": {
                            "content": json.dumps(
                                {
                                    "when": {"fact": "event.amount", "op": "gte", "value": 500},
                                    "then": {"decision": "HOLD", "reason": "ACCOUNT_TAKEOVER", "freeze": False},
                                    "stop": False,
                                }
                            )
                        }
                    }
                ]
            },
        )

    transport = httpx.MockTransport(handler)
    async with httpx.AsyncClient(transport=transport) as client:
        compiler = RuleCompiler(
            providers=[LLMProvider("https://p1.example/v1", "m1", "k1")],
            http_client=client,
        )
        # Clean §1.7 text -> deterministic succeeds, 0 LLM calls
        rs1 = await compiler.compile_ruleset(
            {
                "version": "R-1",
                "default": {"decision": "APPROVE", "reason": "NONE"},
                "rules": [
                    {
                        "id": "R-DET",
                        "priority": 1,
                        "enabled": True,
                        "text": "If the amount is 500 Taka or more, then hold it as an account takeover, and keep checking the rest.",
                    }
                ],
            }
        )
        assert calls == 0
        assert rs1.rules[0].when == {"fact": "event.amount", "op": "gte", "value": 500}

        # Unfamiliar phrasing deterministic can't parse -> falls back to LLM
        rs2 = await compiler.compile_ruleset(
            {
                "version": "R-2",
                "default": {"decision": "APPROVE", "reason": "NONE"},
                "rules": [
                    {
                        "id": "R-UNFAM",
                        "priority": 1,
                        "enabled": True,
                        "text": "Flag whenever 500 Taka or more moves; hold for analysts as account takeover and keep checking the rest.",
                    }
                ],
            }
        )
        assert calls == 1
        assert rs2.rules[0].when == {"fact": "event.amount", "op": "gte", "value": 500}
