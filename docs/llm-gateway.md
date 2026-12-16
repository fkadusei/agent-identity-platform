# LLM gateway

The gateway (`app/gateway/`) is the **only** component that talks to a model
provider. It holds the provider key, so the agent needs no model credential at
all — and because it is the single egress, it is also the right place to cap what
an agent can spend.

## Two identities, two jobs

| Proof | Proves | Used for |
| --- | --- | --- |
| **SPIFFE mTLS** (X.509-SVID) | *a* workload in our trust domain is calling | the connection is refused otherwise |
| **JWT-SVID** (`Authorization: Bearer …`) | *which* workload is calling | keying the per-agent limits |

mTLS alone only says "some workload"; the JWT-SVID names the caller, and the
gateway verifies it against SPIRE's JWKS. The limits are keyed on the resulting
SPIFFE ID — never on a header the caller could set freely, or the limit would be
trivial to bypass.

## Limits

| Env | Meaning | Default |
| --- | --- | --- |
| `LLM_RATE_LIMIT_PER_MINUTE` | requests per minute, per caller (burst guard) | 0 (unlimited) |
| `LLM_TOKEN_BUDGET_PER_DAY` | estimated tokens per day, per caller (cost guard) | 0 (unlimited) |
| `LLM_TENANT_BUDGETS` | per-tenant daily token budgets: `acme:100000,globex:50000` (S41) | empty |
| `LLM_TOOL_BUDGETS` | per-tool-path daily token budgets: `refunds.issue:20000` (S41) | empty |
| `LLM_ROUTES` | model routing by tool then tenant: `tool:refunds.issue=model,tool:…`, `tenant:acme=model` (S41) | empty |

Both are **per caller** and independent: one agent hitting its limit does not
affect another.

On exceed the gateway returns **429** with a `Retry-After` header and writes an
`llm.limited` audit event naming the caller and the reason:

```json
{"event": "llm.limited", "caller": "spiffe://acme.com/ns/agent-platform/sa/agent",
 "reason": "rate limit reached (60 requests/minute)"}
```

Tokens are counted from the provider's `usage` when it reports it, and otherwise
estimated (~4 characters per token). The estimate is deliberately cheap and
provider-agnostic; it is a spend guard, not billing.

## Try it

With a low limit, the second call is refused:

```bash
# in the gateway's env: LLM_RATE_LIMIT_PER_MINUTE=1
./scripts/demo.sh        # the first agent run succeeds, later ones get 429
kubectl -n agent-platform logs deploy/gateway | grep llm.limited
```

Unit tests cover the limiter directly (`app/gateway/tests/test_limits.py`) and the
429 path (`app/gateway/tests/test_gateway.py`).

## Durable counters

The counters live in Postgres when a database is configured (the same
`DATABASE_URL`/`PG*` as the rest of the platform), and in memory otherwise:

| Backend | When | Survives a restart | Shared across replicas |
| --- | --- | --- | --- |
| `PostgresLimiter` | a database is configured | yes | yes |
| `Limiter` (in-memory) | no database | no | no |

The rate window is one row per `(caller, minute)` and the budget one row per
`(caller, day)`, both upserted atomically — so concurrent calls cannot both see a
stale count. Old rows are cleaned up opportunistically.

## Limitations

- **Estimate, not metering.** The token count is approximate; a provider that
  reports `usage` is exact for hosted models, Ollama is estimated.
- **A small over-shoot is possible.** The budget check reads, then the call
  charges; two calls in flight together can slightly exceed the budget. It is a
  spend guard, not an accounting ledger.
- **Tenant/tool metadata is caller-asserted.** The agent sends `X-Tenant` and
  `X-Tool` (the last tool in the run, or `plan`) with its proved SVID, so the
  gateway can key budgets/routes on them; the gateway cannot independently verify
  the tenant/tool context (same residual as S27). The budget still cannot be
  bypassed by a caller changing the header to *raise* its own budget — a
  configured tenant/tool budget is a cap, and the per-caller budget always
  applies too.

## Metrics

The gateway exposes Prometheus counters on its plaintext health listener
(`/metrics` on `8081`, alongside `/healthz` — started only after its SVID is
loaded, and never the model endpoint):

| Metric | Meaning |
| --- | --- |
| `agent_platform_gateway_requests_total{provider,result}` | chat requests by outcome (`ok`, `limited`, `error`) |
| `agent_platform_gateway_tokens_total{provider}` | model tokens charged (provider usage, else the estimate) |
| `agent_platform_gateway_request_seconds{provider}` | provider call latency |
| `agent_platform_gateway_redacted_messages_total` | messages masked before cloud egress (S33) |

Prometheus scrapes it **per pod** (its counters are per-process — like the API's,
a Service target would round-robin and make `rate()` noise), via the `gateway` job
in `deploy/kind/manifests/observability/prometheus.yaml`; the Helm chart scrapes
`gateway:8081` through a `metrics` Service port. Labels are bounded: there is no
caller label (the durable per-caller spend lives in Postgres,
`app/gateway/limits.py`), and no prompt or identity content is ever exported as a
metric.

## Choosing a model — local, hosted, or none

The model is named in exactly one place, and choosing it never touches a manifest
or rebuilds an image:

```bash
./scripts/use-model.sh                      # interactive: local / hosted / none
./scripts/use-model.sh --list               # the local Ollama models
./scripts/use-model.sh --local <model>      # local (the default; stays on this machine)
./scripts/use-model.sh --hosted <base-url> <model>  # any OpenAI-compatible endpoint
./scripts/use-model.sh --stub               # the in-cluster test double (no key)
```

- **Local-first.** Ollama is the default and the only path that keeps the data on
  this machine.
- **Hosted is any OpenAI-compatible endpoint** (OpenAI, Groq, Together, vLLM, …) —
  the standard the gateway already speaks, not a bespoke integration.
- **The key never reaches the agent.** `use-model.sh` writes it to `.env`
  (gitignored) and the `llm-api-key` Secret only the gateway mounts.
- **No model?** `--stub` points the gateway at `app/provider_stub`, a
  deterministic OpenAI-compatible test double, so the whole demo runs without a
  download. It is a test double, not a model.

The script records the choice in `.env` (so `setup.sh` keeps it), re-renders the
`llm-config` ConfigMap, and restarts the gateway — the config is read at startup,
so a ConfigMap change on its own would leave the old model running.

The decision is recorded in [ADR-0015](decisions/ADR-0015-model-selection.md).

**Which model?** The demo's portable default is `qwen3:30b-a3b`; `llama3.2:3b` is a
quarter of the size and much quicker if you want a snappier demo. The difference is not
cosmetic — measured with the eval suite on one machine:

| Model | Eval score | Notes |
| --- | --- | --- |
| `qwen3:30b-a3b` (and its local derivatives) | **6/8** | the misses are the two hardest cases |
| `llama3.2:3b` | 4–5/8 | fails *"PII is refused for a support rep"* — a security guardrail, not a nicety |

Small local models vary run to run, so treat those as indicative rather than exact.
What matters is the class of failure: the 3B picks a plausible tool when it should
refuse, and the guardrail suite is how you see it before your users do.

### Two things a swap taught us

- **A thinking model puts its answer somewhere else.** With `format: json`, a Qwen3-style
  model returns `response` *empty* and the JSON in `thinking` — so the agent reported an
  unparseable reply while the model had answered correctly (1/8 on the evals). The
  gateway now asks for `think: false` and falls back to `thinking`, which took the same
  model from 1/8 to 6/8.
- **The audit had been naming the wrong thing.** `llm.call` recorded the model the
  *caller* asked for, and the agent asks for none — so the field meant "which model
  did someone request", with an empty answer, instead of *"which model decided this"*.
  It now records the model resolved for the call, which is what makes a swap visible in
  the trail:

```
"event": "llm.call", "provider": "ollama", "model": "qwen3-warden-ctx16k:latest",
"caller": "spiffe://acme.com/ns/agent-platform/sa/agent"
```

Checking a swap is therefore three commands: the audit line above after any run,
`./scripts/demo.sh` for the end-to-end path, and `use-model.sh --eval <model>` for a score.
The suites that do not involve a model (`role-tools.sh`, `attack-tests.sh`,
`tenancy-tests.sh`) are unaffected and should stay green.

## Hosted / cloud providers (S17)

Any OpenAI-compatible provider works. Set these in `.env`; `setup.sh` renders them
into the `llm-config` ConfigMap (no manifest edit), and the key is consumed only by
the gateway:

| Env | Meaning |
| --- | --- |
| `LLM_PROVIDER` | `ollama` (default) or `openai-compatible` |
| `LLM_BASE_URL` | the provider's `/v1` base (e.g. `https://api.openai.com/v1`) |
| `LLM_MODEL` | the model to request (required for a hosted provider) |
| `LLM_STRIP_RESPONSE_FORMAT` | `1` drops `response_format` for a provider that rejects it |
| `LLM_API_KEY` | the provider key (gateway only; never the agent) |

Two defects stood between here and there, both fixed:

- **No model reached the provider.** The agent names no model — it asks for an answer,
  not a vendor — and the gateway forwarded the caller's request verbatim, so the
  provider received `model: null` and failed. The gateway now puts the model it
  already resolves (for the audit) into the forwarded request, and fails with a clear
  `500` if a hosted provider has no `LLM_MODEL` configured.
- **`response_format` was forwarded blindly.** A strict provider may reject it; the
  agent also asks for JSON in words, so `LLM_STRIP_RESPONSE_FORMAT=1` drops it.

### Try it with no cloud key

`setup.sh` deploys a **stub** OpenAI-compatible provider in the cluster:

```bash
# in .env
LLM_PROVIDER=openai-compatible
LLM_BASE_URL=http://provider-stub:8080/v1
LLM_MODEL=stub-model
LLM_STRIP_RESPONSE_FORMAT=1
./scripts/setup.sh
./scripts/demo.sh          # a real run through the hosted branch
```

The stub is strict about both defects on purpose: set `STUB_STRICT=1` on its
deployment to make it reject `response_format`.

### What a cloud model may see — the decision

Local-only means a run that reads PII under an approval keeps it on the machine.
Point the gateway at a cloud provider and a multi-step run re-exposes the previous
tool result to that provider (T11). The platform's position (ADR-0013): a cloud
provider is **opt-in**, and the fine control — "this tenant or tool may only use a
local model" — belongs in **policy**, because the gateway cannot see which tool
produced the prompt. It is implemented as S27 (next section).

## Per-tenant/tool budgets and model routing (S41)

The agent attaches two pieces of metadata on its gateway call: `X-Tenant` (the
user's tenant, from the verified token) and `X-Tool` (the tool path of this model
call — the last tool in the run, or `plan` on the first call). The gateway uses
them for two things, both optional and configured by env:

- **Budgets.** `LLM_TENANT_BUDGETS=acme:100000,globex:50000` caps estimated
  tokens per tenant per day; `LLM_TOOL_BUDGETS=refunds.issue:20000` caps tokens
  per tool path per day. Both are durable in Postgres (`llm_scope_daily`) when a
  database is configured, shared across gateway replicas, and charged alongside
  the per-caller budget (`LLM_TOKEN_BUDGET_PER_DAY`). Exceeding any budget returns
  `429` with a reason naming the scope — e.g. `tenant acme token budget reached
  (100000 tokens)`.
- **Routing.** `LLM_ROUTES=tool:refunds.issue=llama3.2:3b,tenant:acme=llama3.2:1b`
  picks the model for a request: a `tool:` match wins over a `tenant:` match, and
  the default (`OLLAMA_MODEL` / `LLM_MODEL`) otherwise. The route change is
  audited as `llm.routed` (`model_from`/`model_to`); `llm.call` and the provider
  span name the routed model. Routing selects a **model**, not a
  provider/egress route: the local-vs-cloud classification (`GET /v1/route`,
  S27) is unchanged, so a local-only run cannot be routed to a cloud endpoint.

Both are guarded by the same trust model as S27: the caller is the proved agent
SVID and the headers are attribution for limits/routing, never authorization.

## Cloud and PII — the policy rule (S27, ADR-0013)

A cloud provider is opt-in. When it is on, **policy decides whether a run may use
it**, because the gateway sees a prompt, not the tool that produced it.

- The gateway reports its route: `GET /v1/route` (mTLS + JWT-SVID) returns
  `{"provider", "model", "route"}`; `route` is `local` for Ollama and the
  in-cluster `provider-stub` (a `.svc` endpoint), and `cloud` for any other
  OpenAI-compatible endpoint.
- Before each model call the agent asks policy `model_decision` with
  `{agent, tenant, tools, route}` — `tools` being the tools already called in the
  run. The rule (`policy/authz.rego`): **local** is allowed for a scoped, trusted
  caller; **cloud** is denied when the run has read a PII tool (`privacy.pii.read`),
  when the tenant is in `local_only_tenants` (`globex`), or when a tool is in
  `local_only_tools`. An unknown route, a missing/empty/`null` tenant, or an
  untrusted agent is denied — fail closed.
- A refusal ends the run `refused` with the policy's reason and records
  `model.refused`; an unknown route is an error, not a model call.
- To change what a tenant or tool may do, edit `local_only_tenants` /
  `local_only_tools` in `policy/authz.rego`, add a test, and roll the bundle out
  ([policy-lifecycle.md](policy-lifecycle.md)).

### Redaction before egress (S33)

On the **cloud** route the gateway masks secrets and personal data in every
message's `content` before the provider call (`app/gateway/redaction.py`): JWTs,
bearer tokens, JSON fields with PII names (email, phone, name, address, card, …),
email addresses, phone numbers and card-like 13–19 digit runs become
`[REDACTED:jwt]` / `[REDACTED:pii]`; a message that changed is counted in an
`llm.redacted` audit event (the count, never the content). Local routes — Ollama
and the in-cluster `provider-stub` — are deliberately **not** redacted: nothing
leaves the machine and the model is meant to see the data. Redaction is a
value-pattern safety net on top of S27's policy rule, not a substitute for it: a
run that has read PII is denied the cloud route outright.

**What it does not do:** the agent is the caller that asks policy — the gateway
still cannot see the tool, and does not independently verify the tenant/PII
context. The agent is trusted code in this model; a compromised agent could skip
the check. The key still lives only in the gateway, and the route is operator
configuration.
