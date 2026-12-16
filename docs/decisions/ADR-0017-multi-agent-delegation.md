# ADR-0017: Multi-agent delegation — trusted agent identities and an RFC 8693 actor chain

- **Status:** Accepted — **implemented** in policy, the SDK, the tools verifier,
  the realm template and the SPIRE registrations.
- **Date:** 2026-12-16
- **Related:** ADR-0002 (token exchange), ADR-0013 (model route), ADR-0014
  (downstream on-behalf-of), S37

## Context

The platform had one trusted agent identity: `spiffe://acme.com/ns/agent-platform/sa/agent`.
The policy's `is_trusted` was an equality check against that one ID, the tools
server's token verifier accepted a single `TRUSTED_WORKLOAD`, and the SDK's
`Delegation` read one actor (`azp`, or `act.sub` for a single level). That is the
right shape for one agent, but it cannot express **one agent delegating a subtask
to another**: a second agent needs its own SPIFFE identity (no shared credential),
a narrower scope than the first, and a way to record *who delegated to whom* in
the token rather than trusting a claim the caller writes.

RFC 8693 already defines the mechanism — chained delegation is represented by a
**nested `act` claim** (each exchange wraps the new actor around the previous
chain), and the optional `actor_token` parameter carries the acting party's token
into the exchange.

## Decision

1. **Two trusted agent identities, not one.** `policy/authz.rego` has
   `trusted_agents := {primary_agent, delegated_agent}`, where `delegated_agent`
   is `spiffe://acme.com/ns/agent-platform/sa/agent-specialist`. `is_trusted`
   checks membership; a rogue identity is still denied.
2. **The delegated agent is scoped read-only.** `delegated_agent_tools` maps the
   specialist to `{crm.customer.read, crm.orders.list, tickets.read}`. A call by a
   listed agent outside its scope is denied with its own reason
   (`denied: delegated agent may not call ...`) before the role matrix matters;
   the user's roles/tenant and approvals still apply on top. Refunds, PII and
   other tools are refused for the specialist even if the user could call them.
3. **The actor chain is checked, not asserted.** The SDK parses the nested
   `act` claims into `Delegation.actors` (current actor first, then each delegator;
   a direct call is `(agent,)`), and `TokenExchanger.exchange` accepts an
   `actor_token` so a delegation exchange records the chain. The tool server
   passes `actors` to policy with the rest of the context; policy denies
   `denied: delegation chain includes an untrusted agent` if **any** actor is not
   in `trusted_agents`. The token verifier accepts multiple trusted workloads
   (`TRUSTED_WORKLOADS` env / `Settings.trusted_workloads`) and the tools server's
   machine-hop allow-list (`ALLOWED_WORKLOADS`) accepts the specialist too.
4. **The second identity exists in both registries.** The Keycloak realm template
   has an `agent-specialist` client with the same `client-jwt` (SPIRE JWKS) +
   token-exchange + audience/tenant mappers as the primary agent; `setup.sh`
   registers the `agent-specialist` service account in SPIRE with a per-agent
   entry. A specialist workload uses that service account, holds no stored
   secret, and proves itself with its own JWT-SVID.
5. **Residual, named.** A specialist pod is not deployed by the default
   manifests; this slice enables and constrains the identity. An existing cluster
   needs a realm re-import (delete the realm or the keycloak database, then
   `setup.sh`) to gain the new Keycloak client, as with any realm-template change
   (S2); the SPIRE entry and policy change land on the next `setup.sh`.

## Consequences

- A subtask can be delegated to a narrower agent without handing it the primary
  agent's credential or the user's password; both hops are auditable
  (`azp`/`act` chain) and both are audience-bound per hop.
- Adding a third agent is a policy entry (identity + tool scope), a realm client,
  a SPIRE entry, and an allow-list entry — no new secret type.
- The chain check is fail-closed on unknown actors, and a token carrying no
  `actors` (older tokens, direct tests) is still governed by `input.agent`; the
  tools server always sends `actors` on real calls.
- If the specialist is ever given a cloud model, S27's model rule applies to it
  like any trusted agent; its read-only scope already keeps it away from PII.

## Alternatives considered

- **Reuse the single agent identity for a second agent** — rejected: two agents
  sharing one credential cannot be scoped or revoked separately, and the audit
  cannot tell them apart.
- **Pass `delegated_by` as a plain request header/claim** — rejected: an asserted
  claim is not a delegation; the token chain is the standards-based record.
- **Give the specialist the full tool set** — rejected: delegation exists to
  narrow power; read-only is the useful default for a subtask agent.
