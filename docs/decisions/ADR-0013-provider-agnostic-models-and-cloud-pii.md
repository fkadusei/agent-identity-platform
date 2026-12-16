# ADR-0013: Provider-agnostic models — and what a cloud model may see

- **Status:** Accepted — **implemented**: the gateway's provider-agnostic path (S17)
  and the cloud-PII policy rule (S27, below).
- **Date:** 2026-10-03
- **Related:** ADR-0006 (synthetic data), ADR-0009 (provider-agnostic LLM + identity-authenticated gateway), ADR-0012 (transport identity), S17

## Context

The gateway (ADR-0009) was built to speak to any OpenAI-compatible provider, but
only the local Ollama path had ever run. Two defects sat in the hosted branch,
both found by reading it: the gateway forwarded the caller's request verbatim and
the agent sends no `model`, so a provider received none and failed; and the
formal `response_format` hint was forwarded to providers that might reject it.
Neither was exercised, so neither was noticed.

Fixing them raised the real question. The default is a **local** model on purpose:
when the agent reads personal data under an approval, nothing leaves the machine.
Point the gateway at a cloud provider and that changes — and **S19/S22** made it
concrete: a multi-step run feeds the previous tool result back into the prompt, so
a run that read PII as step 1 would send it to whichever model the gateway points
at.

## Decision

**Finish the provider-agnostic path, and make a cloud provider opt-in — with the
fine control left to policy.**

- The gateway forwards the **resolved model** (already computed for the audit) and
  fails clearly when a hosted provider has no `LLM_MODEL`. `LLM_STRIP_RESPONSE_FORMAT=1`
  drops `response_format` for a strict provider. Both are covered by tests.
- An in-cluster **stub** OpenAI-compatible provider (`provider-stub`) is deployed by
  `setup.sh`, so the hosted branch is exercised end to end without anyone's cloud key.
- A cloud provider is **opt-in** (you set `LLM_PROVIDER`/`LLM_BASE_URL`/`LLM_API_KEY`);
  local remains the default.
- The control that decides *what* a cloud model may see — "this tenant, or this tool,
  may only use a local model" — belongs in **policy**, not the gateway: the gateway
  sees a prompt, not the tool that produced it, so it cannot make that judgement. It
  is **implemented as S27** (below).

## Implemented as S27 (2026-12-16)

- **Policy** (`policy/authz.rego`): `model_allowed` / `model_reason` / `model_decision`.
  Local is always allowed for a scoped, trusted caller. A **cloud** model is denied
  when the run has read a PII tool's result (S22 feeds it into the next prompt), when
  the tenant is in `local_only_tenants` (`globex`), or when a tool is in
  `local_only_tools` (`privacy.pii.read`). An unknown route, a missing/empty/null
  tenant, or an untrusted agent is denied — fail closed.
- **Gateway** (`app/gateway/app.py`): `GET /v1/route` (mTLS + JWT-SVID) reports the
  route it is configured for: `local` for Ollama and the in-cluster stub
  (`provider-stub`, a `.svc` endpoint); `cloud` for any other OpenAI-compatible
  endpoint. The gateway only reports; policy decides.
- **Agent** (`app/agent/live.py`, `app/agent/llm.py`): before every model call the
  agent asks policy `model_decision` with `{agent, tenant, tools, route}` (the tools
  are the tools already called in this run). A refusal ends the run `refused` with
  policy's reason and audits `model.refused`; an unknown route is an error, not a
  model call. The development direct-provider path (no gateway) is classified
  `cloud`.
- **Also fixed while adding it:** a JSON `null` tenant passed the bare
  `input.tenant` guards (Rego treats `null` as defined; the Python clients send
  `None` as `null`), so an unscoped caller got the default matrix and `allow`.
  `valid_tenant`/`has_tenant` now require a non-empty string tenant; `tools_for_roles`
  defaults to the empty set; tests cover `null` and `""`.
- **Residual, named:** the agent is the caller that asks policy, and the gateway
  cannot independently verify the tenant/PII context (it sees a prompt, not the
  tool). The agent is trusted code in this model; a compromised agent could bypass
  the check. The gateway still holds the key and the route is operator-configured.

## Consequences

- The platform is honestly provider-agnostic: local and hosted models are both real,
  tested paths, and "swap models" no longer means "swap local models".
- Local-by-default keeps PII on-premises unless an operator deliberately opts into a
  cloud provider. Since S27 a cloud route is denied for a run that has read PII and
  for local-only tenants/tools; the agent asks policy before each model call. The
  residual is the agent's trust (above), not an implicit allowance.
- The gateway carries one more configuration surface (`LLM_*`), rendered from `.env`
  into `llm-config` by `setup.sh`.
- A real cloud run still needs a key we do not keep in the repository; the stub makes
  the code path verifiable without one.

## Alternatives considered

- **Local-only forever.** Rejected: the plumbing existed and the defects were real; a
  platform that claims provider-agnosticism should be able to prove it.
- **Gate by tool in the gateway.** Rejected: the gateway never sees the tool — only the
  assembled prompt. A control there would be fiction. Policy is where the platform
  already decides per tool and tenant.
- **Block cloud entirely by default with an allow-list.** Not taken: S27 implements
  the per-tenant/per-tool "local only" rule instead; a tenant that is not local-only
  may use a cloud route when no PII has been read.
