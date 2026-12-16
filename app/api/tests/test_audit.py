"""The audit timeline: authenticated, and scoped to the caller's tenant.

It was neither. The trail names users, tools and decisions, so an open endpoint
told anything that could reach the API about every tenant's activity — including
which of its users had looked at personal data.
"""
from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from agentnhi import Delegation
from app.api.authz import get_verifier
from app.api.main import app
from app.audit.store import AuditStore

MANAGER = Delegation(
    user="manager", workload="spiffe://agent", audience="mcp-tools", roles=("manager",), tenant="acme"
)


class _Verifier:
    def verify(self, token, **_kwargs):
        return MANAGER


@pytest.fixture
def audit(monkeypatch):
    store = AuditStore()
    monkeypatch.setattr("app.api.main._audit", store)
    return store


@pytest.fixture
def client(audit):
    app.dependency_overrides[get_verifier] = lambda: _Verifier()
    yield TestClient(app)
    app.dependency_overrides.clear()


def test_it_needs_a_token():
    assert TestClient(app).get("/audit").status_code == 401


def test_it_shows_your_tenants_events(client, audit):
    audit.append({"ts": 1.0, "event": "tool.allowed", "sub": "priya", "tenant": "acme"})
    got = client.get("/audit", headers={"Authorization": "Bearer x"}).json()
    assert [e["sub"] for e in got] == ["priya"]


def test_another_tenants_events_are_hidden(client, audit):
    audit.append({"ts": 1.0, "event": "tool.allowed", "sub": "grace", "tenant": "globex"})
    assert client.get("/audit", headers={"Authorization": "Bearer x"}).json() == []


def test_it_still_filters(client, audit):
    audit.append({"ts": 1.0, "event": "auth.login", "sub": "alice", "tenant": "acme"})
    audit.append({"ts": 2.0, "event": "tool.denied", "sub": "alice", "tenant": "acme"})
    got = client.get("/audit?event=tool.denied", headers={"Authorization": "Bearer x"}).json()
    assert [e["event"] for e in got] == ["tool.denied"]


# --- tamper-evident chain and export (S39) ------------------------------------


def _seed(audit):
    a = audit.append({"ts": 1.0, "event": "auth.login", "sub": "alice", "tenant": "acme"})
    b = audit.append({"ts": 2.0, "event": "tool.denied", "sub": "bob", "tenant": "acme"})
    audit.append({"ts": 3.0, "event": "tool.allowed", "sub": "grace", "tenant": "globex"})
    return a, b


def test_verify_reports_a_valid_chain(client, audit):
    _, b = _seed(audit)
    got = client.get("/audit/verify", headers={"Authorization": "Bearer x"}).json()
    assert got["ok"] is True
    assert got["checked"] == 2
    assert got["head_seq"] == 2
    assert got["head_hash"] == b["hash"]


def test_verify_detects_a_tampered_record(client, audit):
    _seed(audit)
    for record in audit._records:
        if record["tenant"] == "acme" and record["seq"] == 2:
            record["event"] = "tampered"
    got = client.get("/audit/verify", headers={"Authorization": "Bearer x"}).json()
    assert got["ok"] is False
    assert got["reason"] == "hash mismatch"


def test_export_jsonl_is_oldest_first_scoped_and_sealed(client, audit):
    _seed(audit)
    resp = client.get("/audit/export", headers={"Authorization": "Bearer x"})
    assert resp.status_code == 200
    assert resp.headers["content-type"].startswith("application/x-ndjson")
    assert "attachment" in resp.headers["content-disposition"]
    import json as _json

    lines = [ _json.loads(line) for line in resp.text.splitlines() if line.strip() ]
    assert [r["event"] for r in lines] == ["auth.login", "tool.denied"]
    assert [r["seq"] for r in lines] == [1, 2]
    assert all(r["tenant"] == "acme" and r["hash"] for r in lines)


def test_export_csv_carries_the_chain_fields(client, audit):
    _seed(audit)
    resp = client.get("/audit/export?format=csv", headers={"Authorization": "Bearer x"})
    assert resp.status_code == 200
    assert resp.headers["content-type"].startswith("text/csv")
    lines = resp.text.strip().splitlines()
    assert lines[0].startswith("seq,ts,event,sub,tenant")
    assert "prev_hash" in lines[0] and "hash" in lines[0]
    assert len(lines) == 3  # header + 2 acme records


def test_export_rejects_an_unknown_format(client, audit):
    resp = client.get("/audit/export?format=xml", headers={"Authorization": "Bearer x"})
    assert resp.status_code == 400


def test_verify_and_export_need_a_token():
    client = TestClient(app)
    assert client.get("/audit/verify").status_code == 401
    assert client.get("/audit/export").status_code == 401
