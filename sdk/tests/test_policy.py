"""Policy client: three outcomes, and fail-closed on every error path."""
from __future__ import annotations

from agentnhi import Decision, PolicyClient, Settings
from tests.fakes import FakeClient, FakeResponse


def settings(**overrides) -> Settings:
    base = dict(opa_url="http://opa:8181", policy_path="agentnhi/authz")
    base.update(overrides)
    return Settings(**base)


def decide(response, **kwargs):
    client = FakeClient(response)
    result = PolicyClient(settings(), client=client).decide(
        agent="spiffe://agent", user="alice", tool="refunds.issue", **kwargs
    )
    return result, client


def test_allow():
    result, _ = decide(FakeResponse(200, {"result": {"decision": "allow", "reason": "ok"}}))
    assert result.decision is Decision.ALLOW
    assert result.allowed is True


def test_deny():
    result, _ = decide(FakeResponse(200, {"result": {"decision": "deny", "reason": "no"}}))
    assert result.decision is Decision.DENY
    assert result.allowed is False


def test_require_approval():
    result, _ = decide(
        FakeResponse(200, {"result": {"decision": "require_approval", "reason": "amount > 50"}})
    )
    assert result.decision is Decision.REQUIRE_APPROVAL
    assert result.allowed is False


def test_unknown_decision_fails_closed():
    result, _ = decide(FakeResponse(200, {"result": {"decision": "maybe"}}))
    assert result.decision is Decision.DENY


def test_missing_result_fails_closed():
    result, _ = decide(FakeResponse(200, {}))
    assert result.decision is Decision.DENY


def test_transport_error_fails_closed():
    client = FakeClient(error=RuntimeError("connection refused"))
    result = PolicyClient(settings(), client=client).decide(agent="a", user="u", tool="t")
    assert result.decision is Decision.DENY
    assert "unavailable" in result.reason


def test_http_error_fails_closed():
    result, _ = decide(FakeResponse(500, text="boom"))
    assert result.decision is Decision.DENY


def test_request_payload_and_url():
    result, client = decide(
        FakeResponse(200, {"result": {"decision": "allow"}}), context={"amount": 75}
    )
    call = client.calls[0]
    assert call["url"].endswith("/v1/data/agentnhi/authz")
    assert call["json"]["input"] == {
        "agent": "spiffe://agent",
        "user": "alice",
        "tool": "refunds.issue",
        "amount": 75,
    }


# --- shadow policy mode (S40) -------------------------------------------------


class _RoutingClient:
    def __init__(self, live: dict, shadow):
        self.live = live
        self.shadow = shadow
        self.calls: list[str] = []

    def post(self, url, json=None, timeout=None):  # noqa: A002
        self.calls.append(url)
        if "shadow" in url:
            if isinstance(self.shadow, Exception):
                raise self.shadow
            return FakeResponse(200, {"result": self.shadow})
        return FakeResponse(200, {"result": self.live})


def _capture_audit():
    from agentnhi.audit import set_sink

    events: list = []
    set_sink(events.append)
    return events, set_sink


def test_shadow_policy_is_asked_but_live_decision_is_returned():
    events, set_sink = _capture_audit()
    try:
        client = _RoutingClient(
            live={"decision": "allow", "reason": "allowed: x is within your role"},
            shadow={"decision": "require_approval", "reason": "shadow says approval"},
        )
        settings = Settings(
            opa_url="http://opa:8181",
            policy_path="agentnhi/authz",
            shadow_opa_url="http://opa-shadow:8181",
        )
        result = PolicyClient(settings, client=client).decide(
            agent="spiffe://agent", user="alice", tool="crm.customer.read"
        )
        assert result.decision is Decision.ALLOW  # live, never shadow
        assert client.calls == [
            "http://opa:8181/v1/data/agentnhi/authz",
            "http://opa-shadow:8181/v1/data/agentnhi/authz",
        ]
        diff = [e for e in events if e["event"] == "policy.shadow_diff"]
        assert len(diff) == 1
        assert diff[0]["live"] == "allow"
        assert diff[0]["shadow"] == "require_approval"
        assert diff[0]["tool"] == "crm.customer.read"
    finally:
        set_sink(None)


def test_matching_shadow_decisions_do_not_audit_a_diff():
    events, set_sink = _capture_audit()
    try:
        client = _RoutingClient(
            live={"decision": "allow", "reason": "ok"},
            shadow={"decision": "allow", "reason": "ok"},
        )
        settings = Settings(opa_url="http://opa:8181", shadow_opa_url="http://opa-shadow:8181")
        result = PolicyClient(settings, client=client).decide(agent="a", user="u", tool="t")
        assert result.decision is Decision.ALLOW
        assert [e for e in events if e["event"] == "policy.shadow_diff"] == []
    finally:
        set_sink(None)


def test_an_unavailable_shadow_opa_never_changes_the_live_decision():
    events, set_sink = _capture_audit()
    try:
        client = _RoutingClient(
            live={"decision": "deny", "reason": "denied: no"},
            shadow=RuntimeError("shadow down"),
        )
        settings = Settings(opa_url="http://opa:8181", shadow_opa_url="http://opa-shadow:8181")
        result = PolicyClient(settings, client=client).decide(agent="a", user="u", tool="t")
        assert result.decision is Decision.DENY
        assert any(e["event"] == "policy.shadow_unavailable" for e in events)
    finally:
        set_sink(None)


def test_a_shadow_policy_path_can_differ():
    events, set_sink = _capture_audit()
    try:
        client = _RoutingClient(
            live={"decision": "allow"},
            shadow={"decision": "allow"},
        )
        settings = Settings(
            opa_url="http://opa:8181",
            shadow_opa_url="http://opa-shadow:8181",
            shadow_policy_path="candidate/authz",
        )
        PolicyClient(settings, client=client).decide(agent="a", user="u", tool="t")
        assert client.calls[1] == "http://opa-shadow:8181/v1/data/candidate/authz"
    finally:
        set_sink(None)
