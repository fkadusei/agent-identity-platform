"""The policy enforcement point.

Every tool call goes through :meth:`ToolEnforcer.call`, which:

1. **Verifies the token** — signature, issuer, audience, and the workload it was
   issued to (`azp`). A forwarded token never gets past this.
2. **Asks OPA** — allow / deny / require-approval, deny by default.
3. **Requires a real approval** when policy demands one — confirmed by the
   approvals service, not asserted by the caller.
4. **Executes** the tool only then, and records one audit line either way.

The agent's token is never used to call anything else; this component is where
"the LLM proposes, policy disposes" is actually enforced.
"""
from __future__ import annotations

from dataclasses import dataclass
from enum import Enum
from typing import Any

from agentnhi import Decision, PolicyClient, Settings, TokenRejected, TokenVerifier, audit

from app.common.schema import coerce_args
from app.common.telemetry import span
from app.common import workload
from app.tools import backends
from app.tools.approvals import ApprovalsClient
from app.tools.catalog import TOOLS, Tool


class Outcome(str, Enum):
    OK = "ok"
    DENIED = "denied"
    APPROVAL_REQUIRED = "approval_required"
    ERROR = "error"


@dataclass(frozen=True)
class ToolResult:
    outcome: Outcome
    tool: str
    reason: str = ""
    decision: str | None = None
    result: dict | None = None


def _clean_args(tool: Tool, args: dict) -> dict:
    """Keep only the tool's declared arguments, coerced to their types."""
    return coerce_args(tool.input_schema.get("properties") or {}, args)


class ToolEnforcer:
    def __init__(
        self,
        settings: Settings,
        verifier: TokenVerifier,
        policy: PolicyClient,
        approvals: ApprovalsClient,
        tools: dict[str, Tool] | None = None,
    ):
        self._settings = settings
        self._verifier = verifier
        self._policy = policy
        self._approvals = approvals
        self._tools = tools if tools is not None else TOOLS

    def call(
        self, token: str | None, tool_name: str, args: dict, *, workload_token: str | None = None
    ) -> ToolResult:
        # Which workload is calling, proved at the application layer (S7). The
        # transport already required a chain-verified SVID; this says *who*, so a
        # pod that merely holds some identity cannot reach the tool server. The
        # check is here rather than in a transport handler because both the HTTP
        # and the MCP interfaces call this one method.
        if workload.enabled():
            try:
                caller = workload.check(workload_token)
            except workload.WorkloadRejected as exc:
                audit("tool.workload_rejected", tool=tool_name, reason=str(exc)[:200])
                return ToolResult(Outcome.DENIED, tool_name, f"workload identity rejected: {exc}")

        if not token:
            return ToolResult(Outcome.DENIED, tool_name, "no token presented")

        try:
            delegation = self._verifier.verify(token)
        except TokenRejected as exc:
            audit("tool.identity_rejected", tool=tool_name, reason=str(exc))
            return ToolResult(Outcome.DENIED, tool_name, f"identity rejected: {exc}")

        tool = self._tools.get(tool_name)
        if tool is None:
            audit("tool.unknown", tool=tool_name, sub=delegation.user)
            return ToolResult(Outcome.DENIED, tool_name, "unknown tool")

        call_args = _clean_args(tool, args)
        # The verified approval id is the stable key for a resumed action: the
        # same approval resumed twice must issue one refund, not two (S24). Only
        # tools that declare themselves idempotent receive it, and only when an
        # approval is present — an allowed call has no stable key to dedup on.
        approval_id = args.get("approval_id")
        idempotency_key = str(approval_id) if (tool.idempotent and approval_id) else None
        # A span carrying the identity, so a trace answers "which agent, for
        # which user, and what did policy decide?" — the same question the audit
        # log answers, but end to end.
        with span(
            "policy.decision",
            spiffe_id=delegation.workload,
            sub=delegation.user,
            tenant=delegation.tenant,
            tool=tool_name,
        ) as current:
            decision = self._policy.decide(
                agent=delegation.workload,
                user=delegation.user,
                tool=tool_name,
                context={
                    "roles": list(delegation.roles),
                    "tenant": delegation.tenant,
                    "actors": list(delegation.actors or (delegation.workload,)),
                    **call_args,
                },
            )
            current.set_attribute("decision", decision.decision.value)
            current.set_attribute("reason", decision.reason)
            current.set_attribute("policy_version", decision.policy_version or "dev")

        if decision.decision is Decision.DENY:
            audit(
                "tool.denied",
                spiffe_id=delegation.workload,
                sub=delegation.user,
                tenant=delegation.tenant or "",
                tool=tool_name,
                decision=decision.decision.value,
                reason=decision.reason,
                policy_version=decision.policy_version,
            )
            return ToolResult(Outcome.DENIED, tool_name, decision.reason, decision.decision.value)

        if decision.decision is Decision.REQUIRE_APPROVAL:
            approved = bool(approval_id) and self._approvals.verify(
                str(approval_id),
                tool=tool_name,
                args=call_args,
                user=delegation.user,
                agent=delegation.workload,
                tenant=delegation.tenant or "",
            )
            if not approved:
                audit(
                    "tool.approval_required",
                    spiffe_id=delegation.workload,
                    sub=delegation.user,
                    tenant=delegation.tenant or "",
                    tool=tool_name,
                    reason=decision.reason,
                    policy_version=decision.policy_version,
                )
                return ToolResult(
                    Outcome.APPROVAL_REQUIRED,
                    tool_name,
                    decision.reason,
                    decision.decision.value,
                )

        try:
            # The tenant comes from the identity, never from the caller's args —
            # so a request cannot name a tenant it does not belong to. An
            # idempotent tool also gets the key, so a repeat does not act twice.
            extra = {"idempotency_key": idempotency_key} if tool.idempotent else {}
            # Make the user's token available to the backend, so it can exchange it
            # for a vendor-audienced one (downstream OBO, S28).
            handle = backends.set_subject_token(token)
            try:
                result = tool.handler(**call_args, tenant=delegation.tenant, **extra)
            finally:
                backends.reset_subject_token(handle)
        except Exception as exc:  # noqa: BLE001 - report, do not crash the server
            audit(
                "tool.error",
                spiffe_id=delegation.workload,
                sub=delegation.user,
                tenant=delegation.tenant or "",
                tool=tool_name,
                reason=str(exc)[:200],
            )
            return ToolResult(Outcome.ERROR, tool_name, f"tool failed: {exc}")

        audit(
            "tool.allowed",
            spiffe_id=delegation.workload,
            sub=delegation.user,
            tenant=delegation.tenant or "",
            tool=tool_name,
            decision=decision.decision.value,
            reason=decision.reason,
            policy_version=decision.policy_version,
        )
        # The tool ran and its answer is that it could not do the work — an order
        # that does not exist, say. That is deliberately *not* an error outcome
        # (see test_a_missing_record_is_a_result_not_an_error): the call was
        # allowed, and the answer belongs to the tool. But the answer has to be in
        # the trail, or "did it actually happen?" cannot be answered from the
        # audit — `tool.allowed` records the decision, not what came back, and a
        # refund against a nonexistent order looked exactly like a refund.
        if isinstance(result, dict) and result.get("error"):
            audit(
                "tool.reported_error",
                spiffe_id=delegation.workload,
                sub=delegation.user,
                tenant=delegation.tenant or "",
                tool=tool_name,
                reason=str(result["error"])[:200],
            )
        return ToolResult(
            Outcome.OK,
            tool_name,
            decision.reason,
            decision=decision.decision.value,
            result=result if isinstance(result, dict) else {"result": result},
        )
