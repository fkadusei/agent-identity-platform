"""Out-of-band notification for a new pending approval (S38).

The queue is visible in the console, but a reviewer who is not watching it should
be told. When `APPROVAL_WEBHOOK_URL` is configured the API POSTs a small JSON
payload (never the tool arguments — they may carry personal data) to it; a
failure is recorded and swallowed so a dead webhook can never block an approval
or a tool call. With no URL configured, nothing is sent.
"""
from __future__ import annotations

import os

import httpx

from app.approvals.store import Approval


def approval_webhook_url() -> str:
    return os.environ.get("APPROVAL_WEBHOOK_URL", "").strip()


def notify_pending(
    approval: Approval,
    *,
    url: str | None = None,
    client: httpx.Client | None = None,
    timeout: float = 3.0,
) -> bool:
    """POST the pending-approval notice. Returns True only on a 2xx response."""
    target = (url if url is not None else approval_webhook_url()).strip()
    if not target:
        return False
    payload = {
        "event": "approval.pending",
        "approval_id": approval.id,
        "tool": approval.tool,
        "user": approval.user,
        "tenant": approval.tenant,
        "reason": approval.reason,
        "created_at": approval.created_at,
        "expires_at": approval.expires_at,
    }
    try:
        if client is not None:
            resp = client.post(target, json=payload, timeout=timeout)
        else:
            with httpx.Client() as http:
                resp = http.post(target, json=payload, timeout=timeout)
        resp.raise_for_status()
        return True
    except Exception:  # noqa: BLE001 - a notification must never break the request
        return False
