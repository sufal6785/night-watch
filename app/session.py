"""Per-session state management and deterministic sequencer for Night Watch."""

from __future__ import annotations

import asyncio
import json
from dataclasses import dataclass, field
from typing import Any, Awaitable, Callable

from app.compiler.llm import CompilationFailedError, RuleCompiler, default_compiler
from app.engine import CompiledRuleset, empty_ruleset_from_raw, evaluate_ruleset
from app.ledger import Ledger
from app.validation import MONEY_TYPES, validate_session_and_accounts

PLAIN_ACK: dict[str, Any] = {
    "decision": "ACK",
    "reason_codes": ["NONE"],
    "matched_rules": [],
    "actions": [],
}


class _CompileFailedSentinel:
    """Internal marker indicating ruleset compilation failed (HTTP 422)."""


_COMPILE_FAILED = _CompileFailedSentinel()


def event_fingerprint(event: dict[str, Any]) -> str:
    """Canonical JSON fingerprint excluding received_at."""
    cleaned = {k: v for k, v in event.items() if k != "received_at"}
    return json.dumps(
        cleaned, sort_keys=True, separators=(",", ":"), ensure_ascii=False
    )


@dataclass
class PendingEntry:
    """Buffered out-of-order event waiting for next_seq."""

    fingerprint: str
    event: dict[str, Any]
    future: asyncio.Future[tuple[int, dict[str, Any]]]
    precompile_task: asyncio.Task[Any] | None = None


@dataclass
class SessionState:
    """Isolated state and sequencer for a single simulated night."""

    session_id: str
    config: dict[str, Any]
    known_accounts: set[str]
    ledger: Ledger
    ruleset: CompiledRuleset
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    history: list[dict[str, Any]] = field(default_factory=list)
    ended: bool = False

    # Sequencer state
    next_seq: int = 1
    responses: dict[int, tuple[str, int, dict[str, Any]]] = field(default_factory=dict)
    skipped: set[int] = field(default_factory=set)
    pending: dict[int, PendingEntry] = field(default_factory=dict)
    processing: dict[
        int, tuple[str, asyncio.Future[tuple[int, dict[str, Any]]]]
    ] = field(default_factory=dict)
    gap_timer: asyncio.Task[None] | None = None
    gap_seq: int | None = None


class SessionManager:
    """Registry of isolated night sessions."""

    def __init__(self, compiler: RuleCompiler | None = None) -> None:
        self._sessions: dict[str, SessionState] = {}
        self._compiler: RuleCompiler = compiler or default_compiler

    def set_compiler(self, compiler: RuleCompiler) -> None:
        """Replace the active RuleCompiler (useful for tests)."""
        self._compiler = compiler

    def clear(self) -> None:
        """Cancel timers and reset all sessions (intended for tests)."""
        for session in self._sessions.values():
            if session.gap_timer is not None and not session.gap_timer.done():
                session.gap_timer.cancel()
            for entry in session.pending.values():
                if not entry.future.done():
                    entry.future.cancel()
                if entry.precompile_task is not None and not entry.precompile_task.done():
                    entry.precompile_task.cancel()
        self._sessions.clear()

    def get(self, session_id: str) -> SessionState | None:
        """Return existing session or None."""
        return self._sessions.get(session_id)

    def _start_compile_task(
        self, event: dict[str, Any], gap_wait_s: float = 0.0
    ) -> asyncio.Task[Any] | None:
        """Start compiling SESSION_START/RULES_UPDATE immediately in background."""
        ev_type = event["type"]
        if ev_type == "SESSION_START":
            raw_rules = event["config"]["rules"]
        elif ev_type == "RULES_UPDATE":
            raw_rules = event["rules"]
        else:
            return None

        # Keep budget well inside 8s HTTP timeout (minus any gap wait)
        budget = max(1.0, 5.5 - gap_wait_s)

        async def _run() -> CompiledRuleset | _CompileFailedSentinel:
            try:
                return await self._compiler.compile_ruleset(raw_rules, budget_s=budget)
            except CompilationFailedError:
                return _COMPILE_FAILED

        return asyncio.create_task(_run())

    def _get_or_create_for_event(self, event: dict[str, Any]) -> SessionState:
        """Validate session existence/accounts and return the SessionState."""
        session_id = event["session_id"]
        session = self._sessions.get(session_id)
        known_accounts = session.known_accounts if session is not None else None
        validate_session_and_accounts(event, known_accounts)

        if session is None:
            cfg = event["config"]
            accounts = {acc["account_id"] for acc in cfg["accounts"]}
            session = SessionState(
                session_id=session_id,
                config=cfg,
                known_accounts=accounts,
                ledger=Ledger.from_config(cfg),
                ruleset=empty_ruleset_from_raw(cfg["rules"]),
            )
            self._sessions[session_id] = session
        return session

    async def handle_event(self, event: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        """Route a validated event through its session's sequencer."""
        session = self._get_or_create_for_event(event)
        seq: int = event["seq"]
        fp = event_fingerprint(event)
        loop = asyncio.get_running_loop()

        wait_future: asyncio.Future[tuple[int, dict[str, Any]]] | None = None
        precompile_task: asyncio.Task[Any] | None = None

        async with session.lock:
            if seq in session.responses:
                stored_fp, status, body = session.responses[seq]
                if stored_fp == fp:
                    return status, body
                return 409, {"error": "PAYLOAD_MISMATCH"}

            if seq in session.skipped:
                return 409, {"error": "STALE_SEQ"}

            if seq in session.processing:
                proc_fp, proc_fut = session.processing[seq]
                if proc_fp != fp:
                    return 409, {"error": "PAYLOAD_MISMATCH"}
                wait_future = proc_fut

            elif seq in session.pending:
                pend = session.pending[seq]
                if pend.fingerprint != fp:
                    return 409, {"error": "PAYLOAD_MISMATCH"}
                wait_future = pend.future

            elif seq > session.next_seq:
                fut: asyncio.Future[tuple[int, dict[str, Any]]] = loop.create_future()
                gap_s = session.config["gap_timeout_ms"] / 1000.0
                precompile_task = self._start_compile_task(event, gap_wait_s=gap_s)
                session.pending[seq] = PendingEntry(
                    fingerprint=fp,
                    event=event,
                    future=fut,
                    precompile_task=precompile_task,
                )
                self._ensure_gap_timer_locked(session)
                wait_future = fut

            else:
                # seq == session.next_seq
                self._cancel_gap_timer_locked(session)
                proc_fut = loop.create_future()
                session.processing[seq] = (fp, proc_fut)
                precompile_task = self._start_compile_task(event, gap_wait_s=0.0)

        if wait_future is not None:
            return await asyncio.shield(wait_future)

        compiled_payload = None
        if precompile_task is not None:
            compiled_payload = await precompile_task

        async with session.lock:
            status, body = self._process_in_order(session, event, compiled_payload)
            session.responses[seq] = (fp, status, body)
            session.next_seq += 1
            _, own_fut = session.processing.pop(seq)
            if not own_fut.done():
                own_fut.set_result((status, body))
            await self._drain_locked(session)
            return status, body

    def _cancel_gap_timer_locked(self, session: SessionState) -> None:
        if session.gap_timer is not None and not session.gap_timer.done():
            session.gap_timer.cancel()
        session.gap_timer = None
        session.gap_seq = None

    def _ensure_gap_timer_locked(self, session: SessionState) -> None:
        if not session.pending:
            return
        if session.next_seq in session.processing or session.next_seq in session.pending:
            return
        if session.gap_timer is not None and session.gap_seq == session.next_seq:
            return
        self._cancel_gap_timer_locked(session)
        expected_seq = session.next_seq
        timeout_s = session.config["gap_timeout_ms"] / 1000.0
        session.gap_seq = expected_seq
        session.gap_timer = asyncio.create_task(
            self._gap_timer_fired(session, expected_seq, timeout_s)
        )

    async def _gap_timer_fired(
        self, session: SessionState, expected_seq: int, timeout_s: float
    ) -> None:
        try:
            await asyncio.sleep(timeout_s)
        except asyncio.CancelledError:
            return

        async with session.lock:
            if session.gap_seq != expected_seq or session.next_seq != expected_seq:
                return
            if (
                expected_seq in session.processing
                or expected_seq in session.pending
                or expected_seq in session.responses
            ):
                return
            session.gap_timer = None
            session.gap_seq = None
            session.skipped.add(expected_seq)
            session.next_seq += 1
            await self._drain_locked(session)

    async def _drain_locked(self, session: SessionState) -> None:
        """Drain contiguous buffered events starting at session.next_seq."""
        while session.next_seq in session.pending:
            cur_seq = session.next_seq
            entry = session.pending.pop(cur_seq)
            compiled_payload = None
            if entry.precompile_task is not None:
                if entry.precompile_task.done():
                    compiled_payload = entry.precompile_task.result()
                else:
                    session.processing[cur_seq] = (entry.fingerprint, entry.future)
                    session.lock.release()
                    try:
                        compiled_payload = await entry.precompile_task
                    finally:
                        await session.lock.acquire()
                    session.processing.pop(cur_seq, None)

            status, body = self._process_in_order(
                session, entry.event, compiled_payload
            )
            session.responses[cur_seq] = (entry.fingerprint, status, body)
            session.next_seq += 1
            if not entry.future.done():
                entry.future.set_result((status, body))

        self._ensure_gap_timer_locked(session)

    def _process_in_order(
        self,
        session: SessionState,
        event: dict[str, Any],
        compiled_payload: Any = None,
    ) -> tuple[int, dict[str, Any]]:
        """Process a single event in sequence and append to history."""
        ev_type = event["type"]

        if ev_type == "SESSION_START":
            session.history.append(event)
            if isinstance(compiled_payload, _CompileFailedSentinel):
                session.ruleset = empty_ruleset_from_raw(event["config"]["rules"])
                return 422, {"error": "COMPILATION_FAILED"}
            if isinstance(compiled_payload, CompiledRuleset):
                session.ruleset = compiled_payload
            return 200, dict(PLAIN_ACK)

        if ev_type == "RULES_UPDATE":
            session.history.append(event)
            if isinstance(compiled_payload, _CompileFailedSentinel):
                return 422, {"error": "COMPILATION_FAILED"}
            if isinstance(compiled_payload, CompiledRuleset):
                session.ruleset = compiled_payload
            return 200, dict(PLAIN_ACK)

        if ev_type == "SESSION_END":
            session.ended = True
            session.history.append(event)
            return 200, dict(PLAIN_ACK)

        if ev_type == "ANALYST_VERDICT":
            session.ledger.apply_analyst_verdict(event)
            session.history.append(event)
            return 200, dict(PLAIN_ACK)

        if ev_type not in MONEY_TYPES:
            session.history.append(event)
            return 200, dict(PLAIN_ACK)

        resp = session.ledger.process_money_event(
            event,
            lambda ev: evaluate_ruleset(
                session.ruleset, ev, session.ledger, session.history
            ),
        )
        session.history.append(event)
        return 200, resp


session_manager = SessionManager()
