"""The in-memory audit store: the semantics the durable one has to match."""
from __future__ import annotations

from app.audit.store import AuditStore


def _record(**over):
    record = {
        "ts": 1_700_000_000.0,
        "event": "tool.allowed",
        "sub": "priya",
        "tenant": "acme",
        "tool": "privacy.pii.read",
        "decision": "allow",
    }
    record.update(over)
    return record


def _body(record: dict) -> dict:
    """The record without the S39 seal fields."""
    return {k: v for k, v in record.items() if k not in ("seq", "prev_hash", "hash")}


def test_it_keeps_what_was_appended():
    store = AuditStore()
    store.append(_record())
    got = store.query()
    assert len(got) == 1
    assert _body(got[0]) == _record()
    assert got[0]["seq"] == 1
    assert got[0]["hash"]


def test_newest_first():
    store = AuditStore()
    store.append(_record(event="first"))
    store.append(_record(event="second"))
    assert [r["event"] for r in store.query()] == ["second", "first"]


def test_it_filters_by_event_tool_user_and_tenant():
    store = AuditStore()
    store.append(_record(event="tool.allowed", tool="privacy.pii.read", sub="priya"))
    store.append(_record(event="tool.denied", tool="refunds.issue", sub="alice", tenant="globex"))

    assert len(store.query(event="tool.denied")) == 1
    assert len(store.query(tool="privacy.pii.read")) == 1
    assert len(store.query(sub="alice")) == 1
    assert len(store.query(tenant="acme")) == 1
    assert store.query(tenant="globex")[0]["sub"] == "alice"


def test_tenant_none_means_do_not_filter():
    # The generic audit view wants everything; the privacy view wants one tenant.
    # "" (an unscoped identity) must not be confused with None (no filter).
    store = AuditStore()
    store.append(_record(tenant="acme"))
    store.append(_record(tenant="globex"))
    store.append(_record(tenant=""))
    assert len(store.query()) == 3
    assert len(store.query(tenant="")) == 1


def test_limit_takes_the_newest():
    store = AuditStore()
    for i in range(10):
        store.append(_record(ts=float(i)))
    assert [r["ts"] for r in store.query(limit=3)] == [9.0, 8.0, 7.0]


def test_it_is_bounded():
    store = AuditStore(maxlen=3)
    for i in range(5):
        store.append(_record(ts=float(i)))
    assert [r["ts"] for r in store.query()] == [4.0, 3.0, 2.0]


def test_it_records_events_that_are_not_tool_calls():
    # The trail is every event, not just tool decisions — a login matters too.
    store = AuditStore()
    store.append({"ts": 1.0, "event": "auth.login", "sub": "alice", "tenant": "acme"})
    assert store.query(event="auth.login")[0]["sub"] == "alice"


# --- tamper-evident hash chain and export (S39) -------------------------------


def test_records_are_sealed_in_a_per_tenant_chain():
    store = AuditStore()
    a1 = store.append(_record(tenant="acme", ts=1.0))
    a2 = store.append(_record(tenant="acme", ts=2.0))
    g1 = store.append(_record(tenant="globex", ts=3.0))
    assert a1["seq"] == 1 and a2["seq"] == 2 and g1["seq"] == 1
    assert a2["prev_hash"] == a1["hash"]
    assert g1["prev_hash"] == "0" * 64
    assert store.verify("acme")["ok"] is True
    assert store.verify("acme")["checked"] == 2
    assert store.verify("globex")["ok"] is True


def test_a_tampered_record_breaks_the_chain():
    store = AuditStore()
    store.append(_record(tenant="acme"))
    store.append(_record(tenant="acme", ts=2.0))
    store._records[0]["event"] = "tool.denied"  # newest record, out-of-band edit
    result = store.verify("acme")
    assert result["ok"] is False
    assert result["reason"] == "hash mismatch"


def test_export_is_oldest_first_and_tenant_scoped():
    store = AuditStore()
    store.append(_record(tenant="acme", ts=1.0))
    store.append(_record(tenant="acme", ts=2.0))
    store.append(_record(tenant="globex", ts=3.0))
    exported = store.export("acme")
    assert [r["ts"] for r in exported] == [1.0, 2.0]
    assert all(r["tenant"] == "acme" for r in exported)


def test_verify_reports_truncation_in_the_bounded_memory_store():
    store = AuditStore(maxlen=2)
    for i in range(3):
        store.append(_record(tenant="acme", ts=float(i)))
    result = store.verify("acme")
    assert result["ok"] is True
    assert result["truncated"] is True
    assert result["from_seq"] == 2
    assert result["checked"] == 2
