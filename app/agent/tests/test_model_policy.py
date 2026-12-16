"""The agent asks policy before every model call (S27, ADR-0013).

The gateway is the only egress, but it cannot see which tool produced the prompt.
The agent has the tenant and the tools it has called, so before the model call
it asks policy whether the configured route is allowed, using the route the
gateway reports. A refusal ends the run before the model is called; an unknown
route is an error, not a guess.
"""
from __future__ import annotations

from agentnhi import Settings

from app.agent import llm as agent_llm
from app.agent.live import LiveDeps

AGENT = "spiffe://acme.com/ns/agent-platform/sa/agent"


def _deps(monkeypatch, *, route: str | None = "cloud", tenant: str = "acme"):
    monkeypatch.setenv("AGENT_SPIFFE_ID", AGENT)
    monkeypatch.setattr("app.agent.llm.gateway_route", lambda: route)
    monkeypatch.setattr("app.common.policy.tools_for_roles", lambda *_a, **_k: set())
    monkeypatch.setattr("app.agent.live.audit", lambda *_a, **_k: None)
    return LiveDeps(
        user_token="token",
        tenant=tenant,
        roles=("support_rep",),
        settings=Settings(opa_url="http://opa:8181"),
    )


def test_a_policy_refusal_ends_the_run_before_the_model(monkeypatch):
    seen: dict = {}
    called = {"model": False}

    def fake_model_decision(opa_url, **kwargs):
        seen.update(kwargs)
        return {
            "allowed": False,
            "reason": "denied: this run has read personal data and may only continue on a local model",
        }

    def fake_decide_tool(*_a, **_k):
        called["model"] = True
        return {"tool": "crm.customer.read", "args": {}}

    monkeypatch.setattr("app.common.policy.model_decision", fake_model_decision)
    monkeypatch.setattr("app.agent.live.decide_tool", fake_decide_tool)
    deps = _deps(monkeypatch)

    out = deps.decide(
        "refund the order from the ticket",
        observations=[{"tool": "privacy.pii.read", "result": {"email": "x@example.com"}}],
    )
    assert out["refused"] is True
    assert "personal data" in out["reason"]
    assert called["model"] is False
    assert seen == {
        "agent": AGENT,
        "tenant": "acme",
        "tools": ["privacy.pii.read"],
        "route": "cloud",
    }


def test_an_allowed_route_reaches_the_model(monkeypatch):
    monkeypatch.setattr(
        "app.common.policy.model_decision",
        lambda *_a, **_k: {"allowed": True, "reason": "allowed: cloud model"},
    )
    called = {}

    def fake_decide_tool(task, allowed, unavailable, observations=None, **kwargs):
        called["task"] = task
        called.update(kwargs)
        return {"tool": "crm.customer.read", "args": {}}

    monkeypatch.setattr("app.agent.live.decide_tool", fake_decide_tool)
    deps = _deps(monkeypatch)

    out = deps.decide("read customer c-100")
    assert out["tool"] == "crm.customer.read"
    assert called["task"] == "read customer c-100"
    assert called["tenant"] == "acme"
    assert called["tool"] == "plan"


def test_an_unknown_route_is_an_error_not_a_model_call(monkeypatch):
    called = {"model": False}

    def fake_decide_tool(*_a, **_k):
        called["model"] = True
        return {"tool": "crm.customer.read", "args": {}}

    monkeypatch.setattr("app.agent.live.decide_tool", fake_decide_tool)
    deps = _deps(monkeypatch, route=None)

    out = deps.decide("read customer c-100")
    assert out.get("refused") is not True
    assert "model route" in out["reason"]
    assert called["model"] is False


def test_gateway_route_is_the_gateways_answer(monkeypatch):
    seen: dict = {}

    class _Resp:
        def raise_for_status(self):
            pass

        def json(self):
            return {"route": "local"}

    class _Client:
        def get(self, url, headers=None, timeout=None):
            seen.update(url=url, headers=headers, timeout=timeout)
            return _Resp()

        def close(self):
            pass

    monkeypatch.setenv("LLM_GATEWAY_URL", "https://gateway:8443")
    monkeypatch.setattr("app.agent.llm._mtls_client", lambda: _Client())
    monkeypatch.setattr("app.agent.llm._workload_token", lambda: "tok")

    assert agent_llm.gateway_route() == "local"
    assert seen["url"] == "https://gateway:8443/v1/route"
    assert seen["headers"] == {"Authorization": "Bearer tok"}


def test_no_gateway_is_classified_cloud(monkeypatch):
    monkeypatch.delenv("LLM_GATEWAY_URL", raising=False)
    assert agent_llm.gateway_route() == "cloud"


def test_an_unreachable_gateway_route_is_unknown(monkeypatch):
    class _Boom:
        def get(self, *a, **k):
            raise RuntimeError("down")

        def close(self):
            pass

    monkeypatch.setenv("LLM_GATEWAY_URL", "https://gateway:8443")
    monkeypatch.setattr("app.agent.llm._mtls_client", lambda: _Boom())
    monkeypatch.setattr("app.agent.llm._workload_token", lambda: "tok")
    assert agent_llm.gateway_route() is None


def test_chat_sends_tenant_and_tool_metadata_to_the_gateway(monkeypatch):
    seen: dict = {}

    class _Resp:
        status_code = 200

        def raise_for_status(self):
            pass

        def json(self):
            return {"choices": [{"message": {"role": "assistant", "content": "{}"}}]}

    class _Client:
        def post(self, url, json=None, headers=None, **kwargs):  # noqa: A002
            seen.update(url=url, headers=headers, json=json)
            return _Resp()

        def close(self):
            pass

    monkeypatch.setenv("LLM_GATEWAY_URL", "https://gateway:8443")
    monkeypatch.setattr("app.agent.llm._mtls_client", lambda: _Client())
    monkeypatch.setattr("app.agent.llm._workload_token", lambda: "tok")

    agent_llm._chat("hi", tenant="acme", tool="refunds.issue")
    assert seen["headers"] == {
        "Authorization": "Bearer tok",
        "X-Tenant": "acme",
        "X-Tool": "refunds.issue",
    }
