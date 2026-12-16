package agentnhi.authz

import rego.v1

# =============================================================================
# Authorization policy for the support & refunds platform.
#
# Three outcomes, precedence deny > require_approval > allow.
#
# Input contract:
#   input.agent   the acting workload's SPIFFE ID (from the token's azp)
#   input.actors  optional RFC 8693 actor chain, current actor first (S37); every
#                 actor must be a trusted agent
#   input.user    the human the action is for
#   input.roles   the human's roles, e.g. ["support_rep"]
#   input.tenant  the human's tenant
#   input.tool    the tool being called
#   input.amount  the refund amount (refund tools only)
#
# Output:
#   decision      "allow" | "deny" | "require_approval"
#   reason        one human-readable string (an `else` chain, so never a set)
#
# Tested by policy/tests/authz_test.rego (runs in CI).
# =============================================================================

# The workloads policy trusts to act for a user. The primary agent does the
# user's work; a **delegated agent** (the specialist) is a second SPIFFE identity
# the primary may delegate a subtask to — trusted, but scoped to read-only tools
# (S37, ADR-0017). A plain agent may still be the caller; a forged or unknown
# workload is not trusted.
primary_agent := "spiffe://acme.com/ns/agent-platform/sa/agent"
delegated_agent := "spiffe://acme.com/ns/agent-platform/sa/agent-specialist"
trusted_agents := {primary_agent, delegated_agent}

# Per-agent tool scope. An agent not listed here has no extra restriction beyond
# its roles; a listed agent may only call tools in its set. `globex`'s
# support_rep may not issue refunds — the delegated specialist may not either
# because it cannot call refunds at all.
delegated_agent_tools := {
  delegated_agent: {"crm.customer.read", "crm.orders.list", "tickets.read"},
}

# ---------------------------------------------------------------------------
# WHO MAY CALL WHAT — the review surface, in two layers.
#
# `default_role_tools` is the matrix for every tenant. `tenant_role_tools` lets a
# tenant differ, and it works by **replacement**: a tenant's entry for a role
# replaces the default for that role entirely, and a role the tenant does not
# mention falls back to the default. One place to read, nothing to reconcile, and
# a role nobody mentioned keeps the default rather than silently losing it.
#
# This lives in the *policy file* rather than a data document loaded into OPA on
# purpose: changing a customer's powers is then a reviewed, signed policy
# release, not a config edit that lands with less scrutiny.
#
# A role can only call the tools listed for it, and every tool in the catalogue
# must appear somewhere (a test asserts it against data.tools). Adding a tool
# without granting it to a role leaves it uncallable, by design.
# ---------------------------------------------------------------------------
default_role_tools := {
  "support_rep": {
    "crm.customer.read",
    "crm.orders.list",
    "tickets.read",
    "tickets.reply.draft",
    "refunds.quote",
    "refunds.issue",
  },
  "billing": {"crm.orders.list", "refunds.quote", "refunds.issue"},
  "read_only": {"crm.customer.read", "crm.orders.list", "tickets.read"},
  # `privacy` includes the read tools so the role is usable on its own — you need
  # a customer id before you can read their PII.
  "privacy": {
    "privacy.pii.read",
    "crm.customer.read",
    "crm.orders.list",
    "tickets.read",
  },
  "manager": {"crm.customer.read", "crm.orders.list", "tickets.read", "refunds.quote"},
  "platform_admin": set(),
}

# Per-tenant overrides. The demonstration: the *same* role name with different
# power, decided by which customer you belong to. `globex`'s support reps may
# quote a refund but not issue one.
tenant_role_tools := {
  "globex": {
    "support_rep": {
      "crm.customer.read",
      "crm.orders.list",
      "tickets.read",
      "tickets.reply.draft",
      "refunds.quote",
    },
  },
}

# The tools for one role in one tenant: the tenant's entry if there is one, and
# the default otherwise. The two bodies are mutually exclusive, so this is a
# function rather than a conflict — and a role defined in neither is undefined,
# which denies.
role_tools_for(tenant, role) := tools if {
  tools := tenant_role_tools[tenant][role]
}

role_tools_for(tenant, role) := tools if {
  valid_tenant(tenant)
  tools := default_role_tools[role]
  not tenant_role_tools[tenant][role]
}

# Every role mentioned anywhere: the default matrix, plus any tenant-only role.
known_roles := {role | some role, _ in default_role_tools} | {role |
  some _, per_role in tenant_role_tools
  some role, _ in per_role
}

# The resolved matrix for the *caller's* tenant, for the Roles page. It reads
# input.tenant like `tools_for_roles`, so the page shows what this caller's tenant
# actually has rather than the global default.
role_matrix := {role: role_tools_for(input.tenant, role) | some role in known_roles} if has_tenant

refund_tool := "refunds.issue"
pii_tools := {"privacy.pii.read"}
# Which model route may a run use? (S27, ADR-0013.) Local is always allowed for
# a scoped caller; a cloud model is denied when the run has read a PII tool, when
# the tool that produced an observation is local-only, or when the tenant is
# local-only. These two sets are the operator's policy surface.
local_only_tenants := {"globex"}
local_only_tools := {"privacy.pii.read"}
auto_refund_limit := 50        # <= this: allowed outright
approval_refund_limit := 500   # <= this (and > auto): needs approval; above: denied

# The bundle revision, stamped at build time (scripts/build-bundle.sh) and
# recorded with every decision. Falls back to "dev" for the raw file.
default policy_version := "dev"

policy_version := data.agentnhi.policy_version if data.agentnhi.policy_version

# The tool catalogue, injected at build time. Empty when the raw file is run
# directly (e.g. `opa test policy/`), in which case the unknown-tool rule is
# skipped rather than denying everything.
catalogue := data.tools if data.tools

default catalogue := []

# ---------------------------------------------------------------------------
# Predicates
# ---------------------------------------------------------------------------
is_trusted if input.agent in trusted_agents

is_delegated_agent if {
  some agent, _ in delegated_agent_tools
  input.agent == agent
}

# A delegated agent is held to its scope; every other agent passes this check and
# is still bound by role -> tool policy below.
agent_scope_allows(tool) if not is_delegated_agent

agent_scope_allows(tool) if {
  is_delegated_agent
  tool in delegated_agent_tools[input.agent]
}

has_untrusted_actor if {
  some actor in input.actors
  not actor in trusted_agents
}

# A tenant must be a non-empty string. A JSON null is *defined* in Rego, so a bare
# `input.tenant` guard would let it through — Python clients send `None` as null.
# Found while adding S27; the old unscoped tests only removed the key.
valid_tenant(t) if {
  is_string(t)
  t != ""
}

has_tenant if valid_tenant(input.tenant)

has_role(role) if role in input.roles

# The union of the caller's roles' tools, in the caller's tenant. `input.tenant`
# is not optional: an unscoped identity resolves no tools at all, which is why
# `tools_for_roles` and `may_call` can never disagree about what is offered.
may_call(tool) if {
  has_tenant
  some role in input.roles
  tool in role_tools_for(input.tenant, role)
}

# The tools a set of roles may call — the agent asks for this so the model is
# offered only what it could actually use (the policy stays the enforcement).
default tools_for_roles := set()

tools_for_roles := tools if {
  has_tenant
  tools := {tool | some role in input.roles; some tool in role_tools_for(input.tenant, role)}
}

# A refund must name a positive, numeric amount. Without this a missing or null
# amount falls through to allow.
is_positive_number(v) if {
  is_number(v)
  v > 0
}

# ---------------------------------------------------------------------------
# Deny conditions (each guarded; `deny` is a set, so several may hold)
# ---------------------------------------------------------------------------
deny if not is_trusted

deny if {
  is_trusted
  not has_tenant
}

deny if {
  is_trusted
  has_tenant
  count(catalogue) > 0
  not input.tool in catalogue
}

deny if {
  is_trusted
  has_tenant
  is_delegated_agent
  not agent_scope_allows(input.tool)
}

deny if {
  is_trusted
  has_tenant
  has_untrusted_actor
}

deny if {
  is_trusted
  has_tenant
  not may_call(input.tool)
}

deny if {
  is_trusted
  has_tenant
  startswith(input.tool, "bulk.")
}

deny if {
  is_trusted
  has_tenant
  may_call(input.tool)
  input.tool == refund_tool
  not is_positive_number(input.amount)
}

deny if {
  is_trusted
  has_tenant
  may_call(input.tool)
  input.tool == refund_tool
  is_positive_number(input.amount)
  input.amount > approval_refund_limit
}

# ---------------------------------------------------------------------------
# Approval conditions
# ---------------------------------------------------------------------------
needs_approval if {
  is_trusted
  has_tenant
  may_call(input.tool)
  input.tool == refund_tool
  is_positive_number(input.amount)
  input.amount > auto_refund_limit
  input.amount <= approval_refund_limit
}

needs_approval if {
  is_trusted
  has_tenant
  may_call(input.tool)
  input.tool in pii_tools
  has_role("privacy")
}

# ---------------------------------------------------------------------------
# Allow conditions
# ---------------------------------------------------------------------------
allow if {
  is_trusted
  has_tenant
  may_call(input.tool)
  input.tool != refund_tool
  not input.tool in pii_tools
}

allow if {
  is_trusted
  has_tenant
  may_call(input.tool)
  input.tool == refund_tool
  is_positive_number(input.amount)
  input.amount <= auto_refund_limit
}

# ---------------------------------------------------------------------------
# Resolution
# ---------------------------------------------------------------------------
default decision := "deny"

decision := "deny" if deny

decision := "require_approval" if {
  needs_approval
  not deny
}

decision := "allow" if {
  allow
  not deny
  not needs_approval
}

# ---------------------------------------------------------------------------
# The reason — an `else` chain, so exactly one string is returned. (Separate
# rules for the same name would produce a *set* whenever two bodies matched,
# which the SDK, the audit and the UI all expect to be a string.)
# ---------------------------------------------------------------------------
reason := "denied: untrusted workload identity" if not is_trusted

else := "denied: caller has no tenant (unscoped identity)" if not has_tenant

else := "denied: delegation chain includes an untrusted agent" if {
  is_trusted
  has_tenant
  has_untrusted_actor
}

else := sprintf("denied: delegated agent may not call %v", [input.tool]) if {
  is_trusted
  has_tenant
  is_delegated_agent
  not agent_scope_allows(input.tool)
}

else := sprintf("denied: %v is not a known tool", [input.tool]) if {
  count(catalogue) > 0
  not input.tool in catalogue
}

else := "denied: bulk actions are not permitted" if startswith(input.tool, "bulk.")

else := sprintf("denied: your role may not call %v", [input.tool]) if not may_call(input.tool)

else := "denied: a refund needs a positive, numeric amount" if {
  input.tool == refund_tool
  not is_positive_number(input.amount)
}

else := sprintf(
  "denied: refund of %v exceeds the approval ceiling of %v",
  [input.amount, approval_refund_limit],
) if {
  input.tool == refund_tool
  is_positive_number(input.amount)
  input.amount > approval_refund_limit
}

else := "denied: PII access requires the privacy role" if {
  input.tool in pii_tools
  not has_role("privacy")
}

else := sprintf(
  "requires manager approval: refund of %v is above the auto-approval limit of %v",
  [input.amount, auto_refund_limit],
) if {
  needs_approval
  input.tool == refund_tool
}

else := "requires privacy approval: PII access" if {
  needs_approval
  input.tool in pii_tools
}

else := sprintf("allowed: %v is within your role", [input.tool]) if allow

else := "denied by default: no rule permitted this action"

# ---------------------------------------------------------------------------
# Model route (S27, ADR-0013) — may this run use a cloud model?
#
# The gateway is the only egress, but it sees a prompt, not the tool that
# produced it. The agent has the context (tenant, the tools it has called) and
# asks policy before each model call. Local is always allowed for a scoped
# caller. A cloud model is denied when the run has read a PII tool's result (S22
# feeds that result back into the next prompt), when the tool is local-only, or
# when the tenant is local-only. Unknown route / no tenant / untrusted agent:
# deny — fail closed.
# ---------------------------------------------------------------------------
is_local_only_tenant if {
  has_tenant
  input.tenant in local_only_tenants
}

has_pii_observation if {
  some t in input.tools
  t in pii_tools
}

has_local_only_tool if {
  some t in input.tools
  t in local_only_tools
}

valid_route if input.route in {"local", "cloud"}

default model_allowed := false

model_allowed if {
  is_trusted
  has_tenant
  input.route == "local"
}

model_allowed if {
  is_trusted
  has_tenant
  input.route == "cloud"
  not is_local_only_tenant
  not has_pii_observation
  not has_local_only_tool
}

model_reason := "denied: untrusted workload identity" if not is_trusted

else := "denied: caller has no tenant (unscoped identity)" if not has_tenant

else := "denied: unknown model route" if not valid_route

else := "allowed: local model" if input.route == "local"

else := "allowed: cloud model" if {
  model_allowed
  input.route == "cloud"
}

else := "denied: this tenant may only use a local model" if is_local_only_tenant

else := "denied: this run has read personal data and may only continue on a local model" if has_pii_observation

else := "denied: this tool may only use a local model" if has_local_only_tool

else := "denied: a cloud model is not permitted for this run"

model_decision := {"allowed": model_allowed, "reason": model_reason}
