"""The agent reads the role -> tool matrix from the policy, not a copy."""
from __future__ import annotations

import json

import httpx

from app.common.policy import model_decision, role_matrix, tools_for_roles


def _client(handler) -> httpx.Client:
    return httpx.Client(transport=httpx.MockTransport(handler))


def test_tools_for_roles_asks_the_policy():
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/v1/data/agentnhi/authz/tools_for_roles"
        assert b"support_rep" in request.content
        return httpx.Response(200, json={"result": ["crm.customer.read", "refunds.issue"]})

    got = tools_for_roles("http://opa:8181", ["support_rep"], "acme", client=_client(handler))
    assert got == {"crm.customer.read", "refunds.issue"}


def test_the_tenant_travels_with_the_query():
    """The matrix can differ per tenant (S8), so the tenant is asked about."""
    seen: dict = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen.update(json.loads(request.content)["input"])
        return httpx.Response(200, json={"result": []})

    tools_for_roles("http://opa:8181", ["support_rep"], "globex", client=_client(handler))
    assert seen == {"roles": ["support_rep"], "tenant": "globex"}


def test_an_unscoped_caller_still_names_its_absence():
    """A missing tenant is sent as null rather than omitted, so policy denies it
    explicitly instead of reading an accidentally-defaulted matrix."""
    seen: dict = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen.update(json.loads(request.content)["input"])
        return httpx.Response(200, json={"result": []})

    tools_for_roles("http://opa:8181", ["support_rep"], None, client=_client(handler))
    assert seen == {"roles": ["support_rep"], "tenant": None}


def test_tools_for_roles_fails_closed():
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(500)

    got = tools_for_roles("http://opa:8181", ["support_rep"], "acme", client=_client(handler))
    # Policy unreachable -> offer nothing, rather than everything.
    assert got == set()


def test_tools_for_roles_handles_no_roles():
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={})

    assert tools_for_roles("http://opa:8181", [], "acme", client=_client(handler)) == set()


def test_role_matrix_is_asked_for_one_tenant():
    """The Roles page must describe the caller's tenant, not the global default."""
    seen: dict = {}

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/v1/data/agentnhi/authz/role_matrix"
        seen.update(json.loads(request.content)["input"])
        return httpx.Response(200, json={"result": {"read_only": ["crm.customer.read"]}})

    got = role_matrix("http://opa:8181", "globex", client=_client(handler))
    assert seen == {"tenant": "globex"}
    assert got == {"read_only": ["crm.customer.read"]}


def test_role_matrix_is_empty_when_policy_cannot_answer():
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(500)

    assert role_matrix("http://opa:8181", "acme", client=_client(handler)) == {}


def test_model_decision_asks_policy_with_the_context():
    seen: dict = {}

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/v1/data/agentnhi/authz/model_decision"
        seen.update(json.loads(request.content)["input"])
        return httpx.Response(200, json={"result": {"allowed": True, "reason": "allowed: cloud model"}})

    got = model_decision(
        "http://opa:8181",
        agent="spiffe://acme.com/ns/agent-platform/sa/agent",
        tenant="acme",
        tools=["privacy.pii.read"],
        route="cloud",
        client=_client(handler),
    )
    assert got == {"allowed": True, "reason": "allowed: cloud model"}
    assert seen == {
        "agent": "spiffe://acme.com/ns/agent-platform/sa/agent",
        "tenant": "acme",
        "tools": ["privacy.pii.read"],
        "route": "cloud",
    }


def test_a_refused_model_decision_keeps_the_policys_reason():
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"result": {
            "allowed": False,
            "reason": "denied: this run has read personal data and may only continue on a local model",
        }})

    got = model_decision(
        "http://opa:8181", agent="a", tenant="acme", tools=["privacy.pii.read"], route="cloud",
        client=_client(handler),
    )
    assert got["allowed"] is False
    assert "personal data" in got["reason"]


def test_model_decision_fails_closed_when_policy_is_unreachable():
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(500)

    got = model_decision(
        "http://opa:8181", agent="a", tenant="acme", tools=[], route="local", client=_client(handler)
    )
    assert got["allowed"] is False
    assert "unavailable" in got["reason"]


def test_a_malformed_model_decision_is_not_an_allow():
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"result": True})

    got = model_decision(
        "http://opa:8181", agent="a", tenant="acme", tools=[], route="cloud", client=_client(handler)
    )
    assert got["allowed"] is False
