"""Per-session state management for Night Watch."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
from typing import Any

from app.validation import MONEY_TYPES, ValidationError, validate_session_and_accounts

PLAIN_ACK: dict[str, Any] = {
    "decision": "ACK",
    "reason_codes": ["NONE"],
    "matched_rules": [],
    "actions": [],
}


@dataclass
class SessionState:
    """Isolated state for a single simulated night."""

    session_id: str
    config: dict[str, Any]
    known_accounts: set[str]
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    history: list[dict[str, Any]] = field(default_factory=list)
    ended: bool = False


class SessionManager:
    """Registry of isolated night sessions."""

    def __init__(self) -> None:
        self._sessions: dict[str, SessionState] = {}

    def clear(self) -> None:
        """Reset all sessions (intended for tests)."""
        self._sessions.clear()

    def get(self, session_id: str) -> SessionState | None:
        """Return existing session or None."""
        return self._sessions.get(session_id)

    def get_or_create_for_event(self, event: dict[str, Any]) -> SessionState:
        """Validate session existence/accounts and return the SessionState."""
        session_id = event["session_id"]
        session = self._sessions.get(session_id)
        known_accounts = session.known_accounts if session is not None else None
        validate_session_and_accounts(event, known_accounts)

        if session is None:
            # Must be SESSION_START because validate_session_and_accounts passed
            cfg = event["config"]
            accounts = {acc["account_id"] for acc in cfg["accounts"]}
            session = SessionState(
                session_id=session_id,
                config=cfg,
                known_accounts=accounts,
            )
            self._sessions[session_id] = session
        return session

    async def handle_event(self, event: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        """Handle a validated event within its session lock."""
        session = self.get_or_create_for_event(event)
        async with session.lock:
            return self._process_in_order(session, event)

    def _process_in_order(
        self, session: SessionState, event: dict[str, Any]
    ) -> tuple[int, dict[str, Any]]:
        """Process a single event in sequence and append to history."""
        ev_type = event["type"]
        session.history.append(event)
        if ev_type == "SESSION_END":
            session.ended = True
            return 200, dict(PLAIN_ACK)
        if ev_type not in MONEY_TYPES:
            return 200, dict(PLAIN_ACK)
        # Money events will be handled by the ledger pipeline in Commit 5+.
        return 200, dict(PLAIN_ACK)


session_manager = SessionManager()
