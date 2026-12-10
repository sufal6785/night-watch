"""LLM-backed rule compiler with caching, single-flight, linting, provider chain, and time budget."""

from __future__ import annotations

import asyncio
import json
import logging
import os
import time
from dataclasses import dataclass
from typing import Any

import httpx

from app.compiler.catalog import load_catalog
from app.compiler.deterministic import compile_rule_deterministic
from app.compiler.lint import lint_compiled_rule
from app.engine import CompiledRule, CompiledRuleset

logger = logging.getLogger(__name__)


class CompilationFailedError(Exception):
    """Raised only when a ruleset cannot be compiled at all (HTTP 422)."""


@dataclass(frozen=True)
class LLMProvider:
    """OpenAI-compatible LLM provider configuration loaded from env."""

    base_url: str
    model: str
    api_key: str
    reasoning_effort: str | None = None


# Night 0 exact examples included in the LLM system prompt.
_NIGHT_0_EXAMPLES = [
    {
        "text": (
            "If the customer's SIM was swapped 60 minutes ago or less, and it's a transfer "
            "to a payee they have never paid before, and on top of both of those either the "
            "amount is 50000 Taka or more or the account has already sent 1 or more outgoing "
            "payments (transfers, MFS cash-outs, card payments or bill payments) in the 10 "
            "minutes before this one, then decline it as an account takeover, freeze the "
            "account, and don't check any further rules."
        ),
        "ast": {
            "when": {
                "all": [
                    {"fact": "f.mins_since_sim_swap", "op": "lte", "value": 60},
                    {"fact": "counterparty.is_new", "op": "eq", "value": True},
                    {
                        "any": [
                            {"fact": "event.amount", "op": "gte", "value": 50000},
                            {"fact": "f.out_count_10m", "op": "gte", "value": 1},
                        ]
                    },
                ]
            },
            "then": {"decision": "DECLINE", "reason": "ACCOUNT_TAKEOVER", "freeze": True},
            "stop": True,
        },
    },
    {
        "text": (
            "Decline it as an account takeover and freeze the account when three things come "
            "together: the customer's latest SIM swap was 60 minutes ago or less, it's a "
            "transfer to a payee this customer has never paid before, and either the amount "
            "is at least 50000 Taka or this account already made at least 1 outgoing payment "
            "(a transfer, MFS cash-out, card payment or bill payment) in the 10 minutes "
            "before this one. Once that matches, don't check any further rules."
        ),
        "ast": {
            "when": {
                "all": [
                    {"fact": "f.mins_since_sim_swap", "op": "lte", "value": 60},
                    {"fact": "counterparty.is_new", "op": "eq", "value": True},
                    {
                        "any": [
                            {"fact": "event.amount", "op": "gte", "value": 50000},
                            {"fact": "f.out_count_10m", "op": "gte", "value": 1},
                        ]
                    },
                ]
            },
            "then": {"decision": "DECLINE", "reason": "ACCOUNT_TAKEOVER", "freeze": True},
            "stop": True,
        },
    },
    {
        "text": (
            "If the customer has failed to log in 2 or more times in the 45 minutes before "
            "this event, and their SIM was swapped 60 minutes ago or less, hold it for the "
            "analysts as an account takeover, and keep checking the rest."
        ),
        "ast": {
            "when": {
                "all": [
                    {"fact": "f.failed_logins_45m", "op": "gte", "value": 2},
                    {"fact": "f.mins_since_sim_swap", "op": "lte", "value": 60},
                ]
            },
            "then": {"decision": "HOLD", "reason": "ACCOUNT_TAKEOVER", "freeze": False},
            "stop": False,
        },
    },
]

_RULE_JSON_SCHEMA: dict[str, Any] = {
    "name": "compiled_rule_body",
    "strict": False,
    "schema": {
        "type": "object",
        "required": ["when", "then", "stop"],
        "properties": {
            "when": {"type": "object", "additionalProperties": True},
            "then": {
                "type": "object",
                "required": ["decision", "reason", "freeze"],
                "properties": {
                    "decision": {"type": "string", "enum": ["APPROVE", "HOLD", "DECLINE"]},
                    "reason": {
                        "type": "string",
                        "enum": [
                            "ACCOUNT_TAKEOVER",
                            "MULE_ACTIVITY",
                            "SOCIAL_ENGINEERING_SCAM",
                            "CARD_TESTING",
                            "DORMANT_REACTIVATION",
                            "NONE",
                        ],
                    },
                    "freeze": {"type": "boolean"},
                },
            },
            "stop": {"type": "boolean"},
        },
    },
}


def build_system_prompt() -> str:
    """Build deterministic LLM system prompt from catalog.json, §1.4, §1.7, and Night 0."""
    cat = load_catalog()
    sections = [
        "You translate a single Byte City Bank spoken-English fraud rule into exact JSON AST.",
        "Return ONLY valid JSON with keys: when, then {decision, reason, freeze}, stop.",
        "Do NOT invent id, priority, or enabled.",
        "",
        "## Operators (Rule Language §1.4)",
        "- eq, neq: same JSON type as the fact (strings exact, case-sensitive)",
        "- gt, gte, lt, lte: integer numeric comparison (fact must be non-bool number)",
        "- in, not_in: array",
        "- contains_any: array of strings (case-insensitive NFC substring)",
        "- is_missing: value null (fact is missing or null)",
        "- Combinators: {\"all\": [...]}, {\"any\": [...]}, {\"not\": ...}",
        "",
        "## Wording Conventions (Rule Language §1.7)",
        "- Boundaries: 'X or more'/'at least X' -> gte; 'X or less'/'no more than X'/'at most X' -> lte; 'more than X' -> gt; 'less than X' -> lt.",
        "- 'is not equal to'/'is something other than' -> neq; 'it is not the case that ...' -> not; 'is missing or null' -> is_missing.",
        "- 'is one of'/'is none of' -> in/not_in; 'contains any of these, ignoring case:' -> contains_any.",
        "- Explicit types: 'the number 1' -> 1; 'the string \"7000\"' -> \"7000\"; booleans true/false; null.",
        "- Enum mappings: 'elderly' -> event.customer.segment='ELDERLY'; 'aged 60 or more' -> event.customer.age_band='60+'; 'sent by RTGS' -> event.rail='RTGS'; 'online'/'POS' -> event.entry_mode.",
        "- Outcomes: approve/hold/decline; freeze=true iff 'freeze the account' (only on DECLINE); stop=true iff 'don't check any further rules', false iff 'keep checking the rest'.",
        "- Unknown facts not in the table must use 'unknown.<snake_case>'.",
        "",
        "## Event Types",
        json.dumps(cat["event_types"], ensure_ascii=False),
        "## Event Fields (event.<path>)",
        json.dumps(cat["event_fields"], ensure_ascii=False),
        "## Built-in Facts",
        json.dumps(cat["builtin_facts"], ensure_ascii=False),
        "## Features (f.<name>)",
        json.dumps(
            [{"keyword": f["keyword"], "type": f["type"], "meaning": f["meaning"]} for f in cat["features"]],
            ensure_ascii=False,
        ),
        "## Night 0 Examples",
        json.dumps(_NIGHT_0_EXAMPLES, ensure_ascii=False),
    ]
    return "\n".join(sections)


def load_llm_chain_from_env() -> list[LLMProvider]:
    """Parse LLM_CHAIN from environment variables without hardcoding model names."""
    raw = os.environ.get("LLM_CHAIN", "").strip()
    if not raw:
        return []
    providers: list[LLMProvider] = []
    if raw.startswith("["):
        try:
            items = json.loads(raw)
        except ValueError:
            return []
        if not isinstance(items, list):
            return []
        for item in items:
            if not isinstance(item, dict):
                continue
            base_url = str(item.get("base_url", "")).rstrip("/")
            model = str(item.get("model", ""))
            api_key = str(item.get("api_key", ""))
            if not api_key and item.get("api_key_env"):
                api_key = os.environ.get(str(item["api_key_env"]), "")
            if base_url and model and api_key:
                effort = item.get("reasoning_effort")
                providers.append(
                    LLMProvider(
                        base_url=base_url,
                        model=model,
                        api_key=api_key,
                        reasoning_effort=str(effort) if effort else None,
                    )
                )
        return providers

    # Semicolon-delimited fallback: base_url|model|api_key_or_env;...
    for entry in raw.split(";"):
        parts = [p.strip() for p in entry.split("|")]
        if len(parts) != 3:
            continue
        base_url, model, key_or_env = parts
        api_key = os.environ.get(key_or_env, key_or_env)
        if base_url and model and api_key:
            providers.append(
                LLMProvider(base_url=base_url.rstrip("/"), model=model, api_key=api_key)
            )
    return providers


class RuleCompiler:
    """Async rule compiler with exact-text cache, single-flight, LLM chain, lint, and budget."""

    def __init__(
        self,
        providers: list[LLMProvider] | None = None,
        http_client: httpx.AsyncClient | None = None,
        per_call_timeout_s: float = 4.5,
        total_budget_s: float = 5.5,
        prefer_deterministic: bool = True,
        circuit_cooldown_s: float = 10.0,
    ) -> None:
        self._providers_override = providers
        self._http_client = http_client
        self._owned_client: httpx.AsyncClient | None = None
        self._per_call_timeout_s = per_call_timeout_s
        self._total_budget_s = total_budget_s
        self._prefer_deterministic = prefer_deterministic
        self._circuit_cooldown_s = circuit_cooldown_s
        self._provider_open_until: dict[tuple[str, str], float] = {}
        self._provider_failures: dict[tuple[str, str], int] = {}
        self._cache: dict[str, tuple[dict[str, Any], dict[str, Any], bool]] = {}
        self._inflight: dict[
            str, asyncio.Future[tuple[dict[str, Any], dict[str, Any], bool]]
        ] = {}
        self._system_prompt = build_system_prompt()

    def clear_cache(self) -> None:
        """Clear compiled rule cache and circuit breaker state (intended for tests)."""
        self._cache.clear()
        self._inflight.clear()
        self._provider_open_until.clear()
        self._provider_failures.clear()

    def _get_client(self) -> httpx.AsyncClient:
        if self._http_client is not None:
            return self._http_client
        if self._owned_client is None or self._owned_client.is_closed:
            self._owned_client = httpx.AsyncClient()
        return self._owned_client

    def _get_providers(self) -> list[LLMProvider]:
        if self._providers_override is not None:
            return self._providers_override
        return load_llm_chain_from_env()

    async def _call_provider(
        self,
        client: httpx.AsyncClient,
        provider: LLMProvider,
        messages: list[dict[str, str]],
        timeout_s: float,
    ) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "model": provider.model,
            "temperature": 0,
            "messages": messages,
            "response_format": {
                "type": "json_schema",
                "json_schema": _RULE_JSON_SCHEMA,
            },
        }
        if provider.reasoning_effort is not None:
            payload["reasoning_effort"] = provider.reasoning_effort
        headers = {
            "Authorization": f"Bearer {provider.api_key}",
            "Content-Type": "application/json",
        }
        resp = await client.post(
            f"{provider.base_url}/chat/completions",
            json=payload,
            headers=headers,
            timeout=timeout_s,
        )
        if resp.status_code == 400:
            payload["response_format"] = {"type": "json_object"}
            resp = await client.post(
                f"{provider.base_url}/chat/completions",
                json=payload,
                headers=headers,
                timeout=timeout_s,
            )
        resp.raise_for_status()
        data = resp.json()
        content = data["choices"][0]["message"]["content"].strip()
        if content.startswith("```"):
            lines = content.splitlines()
            if lines and lines[0].startswith("```"):
                lines = lines[1:]
            if lines and lines[-1].strip() == "```":
                lines = lines[:-1]
            content = "\n".join(lines).strip()
        parsed = json.loads(content)
        if not isinstance(parsed, dict):
            raise ValueError("LLM response content is not a JSON object.")
        return parsed

    async def _compile_via_llm(
        self, text: str, deadline: float
    ) -> tuple[dict[str, Any], dict[str, Any], bool] | None:
        providers = self._get_providers()
        if not providers:
            return None

        client = self._get_client()
        now = time.monotonic()
        for provider in providers:
            pkey = (provider.base_url, provider.model)
            if self._provider_open_until.get(pkey, 0.0) > now:
                continue
            messages: list[dict[str, str]] = [
                {"role": "system", "content": self._system_prompt},
                {"role": "user", "content": text},
            ]
            for attempt in range(2):
                remaining = deadline - time.monotonic()
                if remaining < 0.5:
                    return None
                call_timeout = min(self._per_call_timeout_s, remaining)
                try:
                    raw_ast = await self._call_provider(
                        client, provider, messages, call_timeout
                    )
                except Exception as exc:
                    logger.warning(
                        "LLM compile error (%s attempt %d): %s",
                        provider.model,
                        attempt + 1,
                        exc,
                    )
                    fails = self._provider_failures.get(pkey, 0) + 1
                    self._provider_failures[pkey] = fails
                    if fails >= 2:
                        self._provider_open_until[pkey] = (
                            time.monotonic() + self._circuit_cooldown_s
                        )
                    break  # Try next provider on transport/API failure

                when = raw_ast.get("when")
                then = raw_ast.get("then")
                stop = raw_ast.get("stop")
                if (
                    not isinstance(when, dict)
                    or not isinstance(then, dict)
                    or not isinstance(stop, bool)
                ):
                    lint_errors = ["Top-level response must have when (object), then (object), stop (bool)."]
                else:
                    if "freeze" not in then:
                        then = {**then, "freeze": False}
                    candidate = CompiledRule(
                        id="_lint",
                        priority=0,
                        enabled=True,
                        when=when,
                        then=then,
                        stop=stop,
                    )
                    lint_errors = lint_compiled_rule(text, candidate)

                if not lint_errors:
                    self._provider_open_until.pop(pkey, None)
                    self._provider_failures.pop(pkey, None)
                    return when, then, stop

                logger.info(
                    "LLM lint failed (%s attempt %d): %s",
                    provider.model,
                    attempt + 1,
                    lint_errors,
                )
                if attempt == 0:
                    messages.append(
                        {"role": "assistant", "content": json.dumps(raw_ast)}
                    )
                    messages.append(
                        {
                            "role": "user",
                            "content": (
                                "Fix these lint errors and return corrected JSON:\n- "
                                + "\n- ".join(lint_errors)
                            ),
                        }
                    )
        return None

    @staticmethod
    def _has_unknown_fact(cond: dict[str, Any]) -> bool:
        if "fact" in cond:
            return str(cond["fact"]).startswith("unknown.")
        if "all" in cond:
            return any(RuleCompiler._has_unknown_fact(c) for c in cond["all"])
        if "any" in cond:
            return any(RuleCompiler._has_unknown_fact(c) for c in cond["any"])
        if "not" in cond:
            return RuleCompiler._has_unknown_fact(cond["not"])
        return False

    async def compile_rule_text(
        self, text: str, deadline: float
    ) -> tuple[dict[str, Any], dict[str, Any], bool]:
        """Compile rule text: cache -> deterministic+lint -> LLM fallback."""
        if text in self._cache:
            return self._cache[text]

        if text in self._inflight:
            return await asyncio.shield(self._inflight[text])

        loop = asyncio.get_running_loop()
        fut: asyncio.Future[tuple[dict[str, Any], dict[str, Any], bool]] = (
            loop.create_future()
        )
        self._inflight[text] = fut

        try:
            det_res: tuple[dict[str, Any], dict[str, Any], bool] | None = None
            det_clean = False
            if self._prefer_deterministic:
                try:
                    det = compile_rule_deterministic(
                        {"id": "_det", "priority": 0, "enabled": True, "text": text}
                    )
                    if not lint_compiled_rule(text, det):
                        det_res = (det.when, det.then, det.stop)
                        det_clean = not self._has_unknown_fact(det.when)
                except Exception:
                    det_res = None

            if det_res is not None and det_clean:
                self._cache[text] = det_res
                fut.set_result(det_res)
                return det_res

            llm_res = await self._compile_via_llm(text, deadline)
            if llm_res is not None:
                self._cache[text] = llm_res
                fut.set_result(llm_res)
                return llm_res

            if det_res is not None:
                self._cache[text] = det_res
                fut.set_result(det_res)
                return det_res

            det = compile_rule_deterministic(
                {"id": "_det", "priority": 0, "enabled": True, "text": text}
            )
            res = (det.when, det.then, det.stop)
            self._cache[text] = res
            fut.set_result(res)
            return res
        except Exception as exc:
            if not fut.done():
                fut.set_exception(exc)
            raise
        finally:
            self._inflight.pop(text, None)

    async def compile_ruleset(
        self, raw_ruleset: dict[str, Any], budget_s: float | None = None
    ) -> CompiledRuleset:
        """Compile an entire raw ruleset concurrently within the remaining time budget."""
        deadline = time.monotonic() + (
            budget_s if budget_s is not None else self._total_budget_s
        )
        raw_rules: list[dict[str, Any]] = raw_ruleset["rules"]

        async def _compile_one(raw_rule: dict[str, Any]) -> CompiledRule | None:
            try:
                when, then, stop = await self.compile_rule_text(
                    raw_rule["text"], deadline
                )
                return CompiledRule(
                    id=raw_rule["id"],
                    priority=raw_rule["priority"],
                    enabled=raw_rule["enabled"],
                    when=when,
                    then=then,
                    stop=stop,
                )
            except Exception as exc:
                logger.error(
                    "Failed to compile rule %s: %s", raw_rule.get("id"), exc
                )
                return None

        results = await asyncio.gather(*(_compile_one(r) for r in raw_rules))
        compiled = [r for r in results if r is not None]

        if raw_rules and not compiled:
            raise CompilationFailedError("All rules in ruleset failed to compile.")

        default_obj = raw_ruleset["default"]
        return CompiledRuleset(
            version=raw_ruleset["version"],
            default_decision=default_obj["decision"],
            default_reason=default_obj["reason"],
            rules=compiled,
        )


default_compiler = RuleCompiler()
