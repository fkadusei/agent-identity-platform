"""The Postgres audit store: the same semantics, durable and shared.

Runs against a real database when TEST_DATABASE_URL (or PG*) is set (CI provides
one), and is skipped otherwise so the suite stays runnable without Postgres.
"""
from __future__ import annotations

import os

import pytest

from app.audit.store import PostgresAuditStore
from app.common.db import connect

URL = os.environ.get("TEST_DATABASE_URL")
CONFIGURED = bool(URL or os.environ.get("PGHOST"))

pytestmark = pytest.mark.skipif(not CONFIGURED, reason="no TEST_DATABASE_URL / PG* configured")


def _record(**over):
    record = {
        "ts": 1_700_000_000.0,
        "event": "tool.allowed",
        "sub": "priya",
        "tenant": "acme",
        "tool": "privacy.pii.read",
        "decision": "allow",
        "reason": "requires privacy approval: PII access",
    }
    record.update(over)
    return record


@pytest.fixture
def store():
    store = PostgresAuditStore(URL)
    with connect(URL) as conn:
        conn.execute("DELETE FROM audit_events")
        conn.execute("DELETE FROM audit_chain")
    return store


def test_it_round_trips_the_whole_record(store):
    # Not just the indexed columns: the trail has to be readable. S39 adds the
    # chain fields (seq, prev_hash, hash) to every stored record.
    store.append(_record())
    (got,) = store.query()
    assert {k: v for k, v in got.items() if k not in ("seq", "prev_hash", "hash")} == _record()
    assert got["seq"] == 1


def test_two_stores_share_one_trail(store):
    # This is the reason the store exists. Two API replicas used to hold
    # different subsets of the same events; now either one sees all of them.
    other_replica = PostgresAuditStore(URL)
    store.append(_record(event="tool.allowed"))
    other_replica.append(_record(event="tool.denied"))
    assert {r["event"] for r in store.query()} == {"tool.allowed", "tool.denied"}
    assert {r["event"] for r in other_replica.query()} == {"tool.allowed", "tool.denied"}


def test_newest_first(store):
    store.append(_record(event="first"))
    store.append(_record(event="second"))
    assert [r["event"] for r in store.query()] == ["second", "first"]


def test_it_filters_by_tenant(store):
    store.append(_record(tenant="acme"))
    store.append(_record(tenant="globex"))
    assert len(store.query(tenant="acme")) == 1
    assert len(store.query(tenant="globex")) == 1
    assert len(store.query()) == 2


def test_it_filters_by_tool_and_user(store):
    store.append(_record(tool="privacy.pii.read", sub="priya"))
    store.append(_record(tool="refunds.issue", sub="alice"))
    assert store.query(tool="refunds.issue")[0]["sub"] == "alice"
    assert store.query(sub="priya")[0]["tool"] == "privacy.pii.read"


def test_limit_takes_the_newest(store):
    for i in range(5):
        store.append(_record(ts=float(i)))
    assert [r["ts"] for r in store.query(limit=2)] == [4.0, 3.0]


# --- tamper-evident hash chain and export (S39) -------------------------------


def test_records_are_sealed_in_a_per_tenant_chain(store):
    a1 = store.append(_record(tenant="acme", ts=1.0))
    a2 = store.append(_record(tenant="acme", ts=2.0))
    g1 = store.append(_record(tenant="globex", ts=3.0))
    assert a1["seq"] == 1 and a2["seq"] == 2 and g1["seq"] == 1
    assert a2["prev_hash"] == a1["hash"]
    assert store.verify("acme") == {
        "ok": True,
        "checked": 2,
        "head_seq": 2,
        "head_hash": a2["hash"],
        "from_seq": 1,
    }


def test_a_tampered_row_breaks_the_chain(store):
    store.append(_record(tenant="acme"))
    store.append(_record(tenant="acme", ts=2.0))
    with connect(URL) as conn:
        conn.execute(
            "UPDATE audit_events SET record = jsonb_set(record, '{event}', '\"tool.denied\"') "
            "WHERE tenant = 'acme' AND seq = 1"
        )
    result = store.verify("acme")
    assert result["ok"] is False
    assert result["reason"] == "hash mismatch"


def test_a_deleted_row_breaks_the_chain(store):
    for i in range(3):
        store.append(_record(tenant="acme", ts=float(i)))
    with connect(URL) as conn:
        conn.execute("DELETE FROM audit_events WHERE tenant = 'acme' AND seq = 2")
    result = store.verify("acme")
    assert result["ok"] is False
    assert result["reason"] == "sequence gap"


def test_export_is_oldest_first_and_tenant_scoped(store):
    store.append(_record(tenant="acme", ts=1.0))
    store.append(_record(tenant="acme", ts=2.0))
    store.append(_record(tenant="globex", ts=3.0))
    exported = store.export("acme")
    assert [r["ts"] for r in exported] == [1.0, 2.0]
