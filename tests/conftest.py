"""Shared pytest fixtures."""

from __future__ import annotations

import pytest

from app.compiler.llm import default_compiler
from app.session import session_manager


@pytest.fixture
def anyio_backend() -> str:
    """Run anyio tests using asyncio."""
    return "asyncio"


@pytest.fixture(autouse=True)
def _reset_sessions() -> None:
    """Ensure isolated session state and compiler state per test."""
    session_manager.clear()
    default_compiler.clear_cache()
    session_manager.set_compiler(default_compiler)
