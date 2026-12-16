"""Authorization decisions via OPA.

Three outcomes, not two:

* ``allow``            — proceed.
* ``deny``             — refuse.
* ``require_approval`` — pause for an authenticated human decision.

**This client fails closed.** If OPA is unreachable, returns a malformed body,
or returns an unknown decision, the result is ``deny``. A policy system that
fails open is worse than no policy system at all.
"""
from __future__ import annotations

from dataclasses import dataclass
from enum import Enum
from typing import Any

import httpx

from .audit import audit
from .config import Settings


class Decision(str, Enum):
    ALLOW = "allow"
    DENY = "deny"
    REQUIRE_APPROVAL = "require_approval"


@dataclass(frozen=True)
class PolicyResult:
    decision: Decision
    reason: str
    raw: dict | None = None
    policy_version: str | None = None

    @property
    def allowed(self) -> bool:
        return self.decision is Decision.ALLOW


class PolicyClient:
    def __init__(self, settings: Settings, client: Any | None = None):
        self._settings = settings
        self._client = client

    def _post_to(self, base_url: str, path: str, payload: dict) -> Any:
        url = f"{base_url.rstrip('/')}/v1/data/{path}"
        timeout = self._settings.policy_timeout
        if self._client is not None:
            return self._client.post(url, json=payload, timeout=timeout)
        with httpx.Client() as client:
            return client.post(url, json=payload, timeout=timeout)

    def _post(self, payload: dict) -> Any:
        return self._post_to(self._settings.opa_url, self._settings.policy_path, payload)

    def _shadow(self, input_doc: dict, *, tool: str, agent: str) -> None:
        """Evaluate the candidate policy too; log differences; never enforce it.

        Shadow mode is how a policy change is tried before promotion: point
        `OPA_SHADOW_URL` at an OPA serving the candidate bundle, and every tool
        decision is also asked of it. A difference is recorded as
        `policy.shadow_diff`; a shadow error as `policy.shadow_unavailable`.
        The live decision is returned unchanged in every case (S40).
        """
        shadow_url = self._settings.shadow_opa_url
        if not shadow_url:
            return
        shadow_path = self._settings.shadow_policy_path or self._settings.policy_path
        try:
            resp = self._post_to(shadow_url, shadow_path, {"input": input_doc})
            resp.raise_for_status()
            result = (resp.json() or {}).get("result") or {}
            shadow_decision = Decision(result.get("decision"))
            shadow_reason = result.get("reason") or f"policy decision: {shadow_decision.value}"
        except Exception as exc:  # noqa: BLE001 - shadow must never hurt live
            audit("policy.shadow_unavailable", tool=tool, reason=str(exc)[:200])
            return
        return {
            "decision": shadow_decision,
            "reason": shadow_reason,
            "policy_version": result.get("policy_version"),
        }

    def decide(
        self,
        *,
        agent: str,
        user: str,
        tool: str,
        context: dict | None = None,
    ) -> PolicyResult:
        """Return a :class:`PolicyResult`; never raises — denies on any error."""
        input_doc = {"agent": agent, "user": user, "tool": tool}
        if context:
            input_doc.update(context)
        try:
            resp = self._post({"input": input_doc})
            resp.raise_for_status()
            result = (resp.json() or {}).get("result") or {}
        except Exception as exc:  # noqa: BLE001 - fail closed on everything
            audit("policy.unavailable", reason=str(exc)[:200])
            return PolicyResult(Decision.DENY, "policy unavailable — denying (fail closed)")

        raw = result.get("decision")
        try:
            decision = Decision(raw)
        except ValueError:
            audit("policy.invalid", raw=str(raw)[:100])
            return PolicyResult(Decision.DENY, "policy returned no valid decision — denying")

        reason = result.get("reason") or f"policy decision: {decision.value}"
        if self._settings.shadow_opa_url:
            shadow = self._shadow(input_doc, tool=tool, agent=agent)
            if shadow is not None and shadow["decision"] is not decision:
                audit(
                    "policy.shadow_diff",
                    tool=tool,
                    agent=agent,
                    live=decision.value,
                    shadow=shadow["decision"].value,
                    live_reason=reason,
                    shadow_reason=shadow["reason"],
                    live_policy_version=result.get("policy_version"),
                    shadow_policy_version=shadow["policy_version"],
                )
        return PolicyResult(decision, reason, result, result.get("policy_version"))
