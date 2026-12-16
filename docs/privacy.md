# Personal-data access

Reading personal data is the one action here that is as sensitive as a change, so
it gets its own view rather than a row in the generic approval queue.

## The flow

Reading PII needs **two** things, and they are separate controls:

1. the `privacy` role — `policy/authz.rego` allows `privacy.pii.read` only for a
   caller whose token carries it;
2. **manager approval** — `require_approval` fires for every PII read, whatever
   the role, so `priya` cannot quietly read a customer's phone number.

So a single read produces two records about the same act: an approval, and a tool
decision. The **Privacy** tab (manager only) shows both.

## What the view shows

- **Access attempts** — every `privacy.pii.read` decision the tool server made,
  as `held for approval` / `allowed` / `denied`, with the user, the policy reason,
  the bundle revision that decided it, and the time.
- **Approvals** — each PII approval with the customer asked about, who asked, why,
  who decided, and any note.

It is scoped to your tenant, like everything else.

## Where the trail lives

`app/audit/store.py`, with the same two-backend shape as the approvals:
in-memory when no database is configured (so `./start.sh` needs no database), and
a Postgres `audit_events` table when one is. This replaced an in-memory deque in
the API process, which had made the view wrong rather than merely incomplete: with
two API replicas each pod held a *different* subset of the events (measured: 8 and
7), and a rollout cleared it. Now every replica gives the same answer and the
trail survives a restart — verified on kind by posting events, restarting the API,
and reading them back from both pods.

## What a run keeps, and for how long

The audit trail is not the only place a read leaves a mark. Since the agent can
take more than one step (S19), a run's **checkpoint holds what each tool
returned**, in order, and the previous result is shown to the model on the next
step. So a `privacy.pii.read` as the first step of a two-step run leaves the
personal data in the run's state — in Postgres, for as long as the run exists —
and sends it back into the prompt for the second decision.

That is a wider footprint than the audit, which deliberately records *that* a read
happened and not what it returned. It is **accepted as documented behaviour**
rather than prevented (threat T11), and four things bound it today:

- the data is synthetic (ADR-0006), so there is no real person in the checkpoint;
- the model is **local by default**, so re-exposing a result does not move it
  off-site — that is the hop that would, if the gateway were pointed at a cloud
  provider;
- a run's state is not a store: it lives as long as the run, in the same Postgres
  as everything else ([`data-stores.md`](data-stores.md));
- the read itself still needs the `privacy` role and a manager's approval, on
  every attempt.

The control that would close the cloud case is a policy question, not a bug fix:
*may a run that read personal data continue only on a local model?* That is
**S17**, and it is not built. Until it is, the answer to "does personal data reach
the model?" is: only the model you already chose, which is local by default.

## Cloud models and personal data

A run that has read PII may only continue on a **local** model. The rule is in
policy (S27, ADR-0013): the gateway reports whether it is configured local or
cloud, and the agent asks policy before every model call; a cloud model is denied
after a `privacy.pii.read`, for the `globex` tenant (`local_only_tenants`) and for
tools in `local_only_tools`. Local is always allowed for a scoped caller. On the
cloud route the gateway also redacts tokens, email addresses, phone numbers,
card-like digit runs and JSON PII fields before egress (S33) and audits how many
messages changed. See
[`llm-gateway.md`](llm-gateway.md) for the rule and its residual (the agent is the
one that asks policy; the gateway cannot see the tool).

## Refusals before the tool server

The agent is only offered the tools your role may call (`allowed_tools()` from the
same policy), so a request that needs a tool you cannot have is refused *before*
the tool server ever sees it — no `tool.denied` is emitted, because nothing was
attempted. Two things now cover that:

- the run reports `status: "refused"`, distinct from `error` (something broken);
- the agent records an `agent.refused` event with the user, the tenant, and the
  reason — **not** the task text, which is free-form and may itself contain the
  personal data this view exists to protect.

When the model names a tool it may not call — it is told which tools are *not*
permitted, precisely so it does not silently substitute another — the record names
it, and the refusal appears here as a row: *alice · refused · privacy.pii.read*.
`decide_tool` refuses that outright rather than letting the model pick something
else instead (`app/agent/llm.py`).

**The honest limit:** a small model often just *declines* instead of naming the
tool it wanted. When that happens the refusal is still recorded and still shows in
the generic **Audit** tab, but it cannot be attributed to `privacy.pii.read`, so it
does not appear in this view. Attribution depends on the model naming a tool, which
is why it is recorded as a separate event rather than guessed at from the task
text.

## Trying it

In the UI, as `priya` (privacy): *"Read the personal data (name, email, phone) of
customer c-100"* — it is held for approval. Sign in as `manager`, approve it in
**Approvals**, then re-run as `priya`. The **Privacy** tab shows the held attempt,
the approval, and the completed read.
