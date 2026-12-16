"""The durable limiter: the same policy, in Postgres.

Runs against a real database when TEST_DATABASE_URL (or PG*) is set, and is
skipped otherwise so the suite stays runnable without Postgres.
"""
from __future__ import annotations

import os
import uuid

import pytest

from app.gateway.limits import PostgresLimiter

URL = os.environ.get("TEST_DATABASE_URL")
CONFIGURED = bool(URL or os.environ.get("PGHOST"))

pytestmark = pytest.mark.skipif(
    not CONFIGURED, reason="no database configured (set TEST_DATABASE_URL or PG*)"
)


@pytest.fixture
def caller() -> str:
    return f"spiffe://test/{uuid.uuid4().hex[:8]}"


def _limiter(**kwargs) -> PostgresLimiter:
    return PostgresLimiter(URL, **kwargs)


def test_rate_limit_is_per_caller(caller):
    limiter = _limiter(requests_per_minute=2)
    assert limiter.check(caller).allowed
    assert limiter.check(caller).allowed
    denied = limiter.check(caller)
    assert not denied.allowed
    assert "rate limit" in denied.reason
    assert limiter.check(f"{caller}/other").allowed


def test_token_budget_is_per_caller(caller):
    limiter = _limiter(tokens_per_day=100)
    assert limiter.check(caller).allowed
    limiter.charge(caller, 120)
    denied = limiter.check(caller)
    assert not denied.allowed
    assert "budget" in denied.reason


def test_counters_survive_a_restart(caller):
    # A second instance stands in for a restarted gateway: the counter is shared.
    _limiter(tokens_per_day=1000).charge(caller, 250)
    assert _limiter(tokens_per_day=1000).used_today(caller) == 250


def test_used_today_accumulates(caller):
    limiter = _limiter(tokens_per_day=1000)
    limiter.charge(caller, 40)
    limiter.charge(caller, 60)
    assert limiter.used_today(caller) == 100


# --- per-tenant and per-tool budgets (S41) -----------------------------------


def test_tenant_and_tool_budgets_are_durable(caller):
    tenant = f"tenant-{uuid.uuid4().hex[:8]}"
    tool = f"tool-{uuid.uuid4().hex[:8]}"
    limiter = _limiter(tenant_budgets={tenant: 100}, tool_budgets={tool: 200})
    limiter.charge(caller, 120, tenant=tenant, tool=tool)
    other = _limiter(tenant_budgets={tenant: 100}, tool_budgets={tool: 200})
    denied = other.check(caller, tenant=tenant)
    assert not denied.allowed and f"tenant {tenant}" in denied.reason
    assert other.check(caller, tool=tool).allowed  # tool budget still under 200
    other.charge(caller, 100, tenant=tenant, tool=tool)
    denied_tool = other.check(caller, tool=tool)
    assert not denied_tool.allowed and f"tool {tool}" in denied_tool.reason
    assert other.used_scope("tenant", tenant) == 220
    assert other.used_scope("tool", tool) == 220
