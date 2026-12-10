"""Tests for the /health endpoint and scaffold."""

from __future__ import annotations

import httpx
import pytest

from app.main import app


@pytest.mark.anyio
async def test_health_returns_ok() -> None:
    """GET /health returns 200 and {"status": "ok"}."""
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        resp = await client.get("/health")
    assert resp.status_code == 200
    assert resp.json() == {"status": "ok"}
