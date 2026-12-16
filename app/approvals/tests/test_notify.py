"""Approval webhook notifications (S38): payload, failure swallowing, no-url no-op."""
from __future__ import annotations

from app.approvals.notify import notify_pending
from app.approvals.store import Approval


def _approval() -> Approval:
    return Approval(
        id="ap-1",
        tool="refunds.issue",
        args={"order_id": "o-1001", "amount": 200},
        user="alice",
        agent="spiffe://acme.com/ns/agent-platform/sa/agent",
        reason="refund above the auto-approval limit",
        tenant="acme",
        expires_at=1_900_000_000.0,
    )


class _Resp:
    def __init__(self, error: Exception | None = None):
        self._error = error

    def raise_for_status(self):
        if self._error:
            raise self._error


class _Client:
    def __init__(self, error: Exception | None = None):
        self.calls: list[dict] = []
        self._error = error

    def post(self, url, json=None, timeout=None):  # noqa: A002
        self.calls.append({"url": url, "json": json, "timeout": timeout})
        return _Resp(self._error)


def test_no_url_means_no_notification(monkeypatch):
    monkeypatch.delenv("APPROVAL_WEBHOOK_URL", raising=False)
    client = _Client()
    assert notify_pending(_approval(), client=client) is False
    assert client.calls == []


def test_a_configured_url_receives_the_pending_notice(monkeypatch):
    monkeypatch.setenv("APPROVAL_WEBHOOK_URL", "https://hooks.example/approvals")
    client = _Client()
    assert notify_pending(_approval(), client=client) is True
    call = client.calls[0]
    assert call["url"] == "https://hooks.example/approvals"
    assert call["json"]["event"] == "approval.pending"
    assert call["json"]["approval_id"] == "ap-1"
    assert call["json"]["tool"] == "refunds.issue"
    assert call["json"]["expires_at"] == 1_900_000_000.0
    # Tool arguments may carry personal data; they are not sent to the webhook.
    assert "args" not in call["json"]


def test_a_failing_webhook_returns_false_instead_of_raising():
    client = _Client(error=RuntimeError("boom"))
    assert notify_pending(_approval(), url="https://hooks.example/approvals", client=client) is False
