# HANDOFF

**The resume-here document.** Updated at the end of every work session.

> Machine-specific notes (absolute paths, local tool locations, the SSH signing
> setup) live in `NOTES.md`, which is **gitignored** — this file is the
> project-level record.

---

- **Project:** agent-identity-platform — an identity and authorization layer for
  AI agents (SPIFFE workload identity → OAuth delegation → OPA authorization →
  human approval → audit, with tenancy).
- **Status:** **Phases 1–3 complete**, both gates closed, and **every threat in
  the threat model addressed**. The platform runs end to end on a 3-node
  Kubernetes cluster (kind) and has grown a set of production-hardening slices
  beyond the original plan. The 2026-09-16 gateway outage is fixed — see S13 and
  S15 in [`docs/backlog.md`](docs/backlog.md). **S18** taught the agent to ask for a
  missing argument instead of refusing, **S19** lets it take more than one bounded
  step, **S20** stops it inventing an identifier, and **S21** stops "allowed" reading
  as "it happened"; the agent-upgrade work is complete, and **S22** writes down what
  that loop now keeps and re-exposes. **S17** finished the provider-agnostic path
  (cloud is opt-in; the PII decision is ADR-0013), **S23** added a revocation denylist
  and a one-command runbook, **S24** closed the refund-idempotency gap, and **S25**
  added cross-page search, **S26** reaps a retired workload's SPIRE entry and
  Keycloak client, **S28** made the vendor call on-behalf-of the user (a second token
  exchange, ADR-0014), **S29** hardened revocation (a fail-closed option, and a refusal
  that names the revocation), **S31** polished the docs search, **S32** moved the
  signing keys to P-384 / ES384 (CNSA 1.0 level; ADR-0016), **S27** made the
  PII-to-cloud model rule policy (ADR-0013), **S33** redacts secrets and PII in
  the gateway before a cloud model sees a prompt (T8), **S34** adds Alertmanager
  plus crash-loop and SPIRE alerts (kube-state-metrics), **S35** exposes and
  scrapes the gateway's own metrics, and **S36** records the leaf-key limit
  (X.509-SVID leaf keys stay EC P-256 until SPIRE supports P-384 leaves), and
  **S37** adds multi-agent delegation (a read-only specialist identity, policy
  scope, RFC 8693 actor chain), **S38** makes approvals expire and can notify
  reviewers by webhook, **S39** seals audit records into a per-tenant hash chain
  with verify + export, and **S40** adds policy shadow / dry-run mode.
  **S41** adds gateway per-tenant/tool budgets and model routing, and **S42**
  reconciles the Keycloak realm's clients/mappers without deleting the realm,
  **S43** makes the SPIRE agent self-heal (SVID-chain probe + wiping
  entrypoint), **S44** adds Postgres backup + restore verification, and **S45**
  adds nightly live evals. Done: **S1–S29, S31–S45**; reserved: **S30**.
- **Repo:** `github.com/fkadusei/agent-identity-platform` — **public**, MIT.
- **Last updated:** 2026-12-16

## Resuming work in a fresh session

A new session needs **none** of the previous conversation. In order:

1. **Read this file and [`docs/backlog.md`](docs/backlog.md).** The slice entries
   carry what each change was, why, and how it was verified — that is the memory.
2. **Check the tree is what you think it is:** `git log --oneline -1`, `git status`,
   and `./scripts/check-images.sh` (the cluster must be stamped at HEAD; see the
   gotcha below).
3. **Run the suites before changing anything** (next section), so a failure is
   theirs and not yours.
4. **Take the next item from "Immediate next task"** and follow the house rhythm:
   branch → PR → the ten required checks → squash merge → rebuild the six images
   from a clean HEAD → verify on the cluster.
5. **If a change alters behaviour a page describes, change the page in the same
   PR** — `scripts/check-docs-pages.py` enforces it, including that quoted code
   still matches its source.

What a fresh session does *not* have is the reasoning from the conversation that
produced the code. That is exactly why decisions are written where they belong —
ADRs, backlog entries, the pages, commit messages — rather than only in chat. When
a session ends with something only in the transcript, write it down first; the next
one will not have this one's memory.

## Resume in 60 seconds

```sh
./start.sh          # brings it up (builds on first run, resumes after) + prints the URL
./status.sh         # is it up? how many pods ready? what URL?
./stop.sh           # stop it (keeps data); ./stop.sh --delete removes the cluster
```

Then open **https://localhost:8443**. Demo users:

> The certificate is one `setup.sh` generates, not a public CA's — the browser
> will ask you to trust it once (import `.edge/ca.crt`, gitignored). The command
> line equivalents below all use `--cacert .edge/ca.crt`; nothing uses `-k`.
> TLS terminates at the ingress, not on the api's own listener (S7b).

| user | password | role | can |
| --- | --- | --- | --- |
| `alice` | `alice123` | support_rep | everything but PII |
| `bella` | `bella123` | billing | orders + refunds only |
| `dana` | `dana1234` | read_only | reads only |
| `priya` | `priya123` | privacy | reads PII (with approval) + the basic reads |
| `manager` | `manager123` | manager | reads + refund quotes; approves |
| `admin` | `admin123` | platform_admin | administers users; no tools, no approvals |
| `grace` | `grace123` | support_rep (tenant `globex`) | the second tenant |

## Test everything

```sh
.venv/bin/python -m pytest -q          # app: 348 passed (30 Postgres tests skip)
sdk/.venv/bin/python -m pytest sdk -q  # SDK: 46 passed (quiet config: no summary line,
                                       #   so check the exit code or count the dots)
docker run --rm -v "$PWD":/w -w /w openpolicyagent/opa:1.9.0 test policy/   # policy: 74 passed
(cd docker/spire-agent-tools && go test ./...)   # S43 agent entrypoint + probe tests
python3 scripts/check-docs-pages.py    # the pages: nav, links, and every quoted line
```

The Postgres-backed tests **skip** without a database. To run them:

```sh
docker run -d --rm --name ap-test-pg -e POSTGRES_DB=agent_platform \
  -e POSTGRES_USER=agent -e POSTGRES_PASSWORD=agent -p 55432:5432 postgres:17-alpine
PGHOST=localhost PGPORT=55432 PGUSER=agent PGPASSWORD=agent PGDATABASE=agent_platform \
  .venv/bin/python -m pytest -q
docker rm -f ap-test-pg
```

End-to-end, on the cluster:

```sh
./scripts/demo.sh           # read -> $200 refund -> approval -> issued
./scripts/attack-tests.sh   # all six attacks blocked
./scripts/tenancy-tests.sh  # tenant isolation: claim -> policy -> data
./scripts/role-tools.sh     # who may call which tool (no LLM)
./scripts/tls-check.sh      # mesh edges mTLS, SPIFFE hops named, the browser edge verified
./scripts/ha-check.sh       # replicas spread; an eviction is survivable
./logs.sh --last            # a trace of every interaction
```

## What is built

**Phase 1 — the platform.**
- `sdk/agentnhi/` — identity (SVIDs), RFC 8693 exchange, token verification
  (`aud` + `azp`), policy client (fail-closed), audit (redaction).
- `policy/authz.rego` — role → tool matrix; allow / deny / require-approval;
  deny-by-default.
- `app/simulators/` — synthetic CRM/orders/payments/ticketing.
- `app/tools/` — the policy enforcement point (HTTP + MCP transports).
- `app/approvals/` + `app/api/` — approvals, tasks, audit, login/enrollment,
  user administration.
- `app/agent/` — LangGraph with approval interrupts.
- `app/web/` — the React UI (console, approvals, **roles**, audit, admin).
- `deploy/kind/` + `scripts/` — the local cluster and the demo suites.

**Phase 2 — hardening.**
- **LLM gateway** (`app/gateway/`) — SPIFFE mTLS; the agent holds no model
  credential. Per-agent rate and cost limits, keyed on the caller's
  JWT-SVID-proven SPIFFE ID, durable in Postgres (`docs/llm-gateway.md`).
- **Secrets out of git/manifests** — generated into a gitignored `.env`, rendered
  into the realm, mounted as Secrets (`docs/secrets.md`).
- **Observability** — OpenTelemetry traces with identity attributes → collector →
  Jaeger; platform metrics → Prometheus → a provisioned Grafana dashboard
  (`docs/observability.md`).
- **Policy lifecycle** — a versioned bundle; every decision names its revision
  (`docs/policy-lifecycle.md`).
- **Supply chain** — keyless cosign signing + a Kyverno admission policy
  (`docs/supply-chain.md`, ADR-0010).
- **Enrollment + role administration** — self-service signup (toggleable), admin
  user management via a least-privilege Keycloak service account, real login,
  server-side role enforcement (ADR-0011, `docs/enrollment-and-roles.md`).
- **UI polish**, and the **operator guide** (`docs/operator-guide.

**S39 is closed** — audit records are hash-chained per tenant (`seq`, `prev_hash`,
`hash`); `GET /audit/verify` recomputes the chain and `GET /audit/export`
(`jsonl`/`csv`) exports it oldest-first with the chain; Postgres uses a locked
`audit_chain` head and backfills legacy rows; in-memory is bounded and reports
truncation.

**S40 is closed** — `OPA_SHADOW_URL` makes the SDK `PolicyClient` evaluate a
candidate policy alongside the live one; differences audit as
`policy.shadow_diff`, shadow failures as `policy.shadow_unavailable`, and the
live decision is never changed. Docs in `policy-lifecycle.md`.

**S41 is closed** — the gateway accepts `X-Tenant`/`X-Tool` attribution from the
agent, enforces optional per-tenant/per-tool daily token budgets (in-memory and
Postgres `llm_scope_daily`) alongside the per-caller budget, and routes the model
via `LLM_ROUTES` (tool match before tenant), auditing `llm.routed`; the S27
local/cloud route is unchanged.

**S42 is closed** — `app/api/realm_reconcile.py` + `scripts/reconcile-realm.sh`
(run by `setup.sh` step 9b) reconcile clients, protocol mappers and client
secrets from the rendered realm template into an existing realm, idempotently;
verified live on the cluster (created the missing `agent-specialist` client,
second run no-op). Realm roles and key providers still need a re-import.

**S43 is closed** — the SPIRE agent image carries `agent-entrypoint` (clears the
emptyDir data dir + stale socket on every container start, then starts the agent)
and `agent-probe` (liveness/readiness: cached SVID present, not expiring within
1m, chains to the current bundle), replacing `spire-agent healthcheck`;
`scripts/reconcile-realm.sh` now targets `-c api`.

**S44 is closed** — `scripts/backup.sh` dumps `agent_platform`, `spire` and
`keycloak` with a SHA-256 manifest; `scripts/restore-check.sh` restores into temp
databases and compares every table's count + content digest, dropping the temps
afterwards. Verified live (3 DBs / 114 tables matched; corrupted dump rejected).

**S45 is closed** — `evals.py --json` report; `scripts/nightly-evals.sh` runs
live evals in an agent pod and enforces `NIGHTLY_EVAL_MIN_PASS` (default 5/11),
writing a step summary; `.github/workflows/nightly-evals.yml` schedules it on a
self-hosted runner labelled `self-hosted, agent-platform` (or run the script from
cron/launchd). Live check on kind: **6/11 passed** against `llama3.2:3b`
(threshold 5) — the script wrote the summary and exited 0.md`).

**Phase 3 — deploy and adoption.**
- **Helm chart** (`deploy/helm/agent-platform`) — values-driven, ingress/TLS.
- **CI/CD with an approval gate** — `release.yml` builds/signs images, the bundle
  and the chart; `deploy.yml` verifies signatures and applies the chart behind a
  GitHub Environment approval gate (`docs/ci-cd.md`).
- **Managed data stores** — approvals and run checkpoints durable in Postgres
  (`docs/data-stores.md`).
- **Real sandbox integrations** — a backend seam (simulator | HTTP) plus a
  sandbox service that keeps its own state on a volume, so a restart continues the
  demo (S9, `docs/integrations.md`).
- **Adoption guide** (`docs/real-world-adoption.md`).

**Since then (beyond the original plan).**
- **Download-and-run onboarding** — `scripts/doctor.sh` checks the machine before
  a 10-minute build; `scripts/use-model.sh` picks a local (Ollama), hosted
  (any OpenAI-compatible endpoint) or no-model (the in-cluster stub) path
  (ADR-0015); and `setup.sh` falls back to the stub when no local model is
  present, so a clone runs without a multi-GB download.
- **Multi-tenant isolation (threat T9)** and **tenancy depth** — the tenant is an
  identity attribute; policy denies an unscoped caller; every data accessor scopes
  by tenant; approvals are tenant-scoped (`docs/tenancy.md`).
- **TLS/mTLS everywhere** — SPIFFE (with a named caller) on every hop between
  workloads we own, a service mesh (Linkerd) for the third-party and simulated
  hops, **and the browser edge terminated at an ingress with a certificate we
  generate and verify** (S7b). The boundary is recorded in ADR-0012
  (`docs/tls.md`).
- **HA for the app tier** — api/tools/agent/gateway/opa at 2 replicas with
  anti-affinity and PodDisruptionBudgets (`docs/ha.md`).
- **Autoscaling** — those services scale 2→5, and the api also on the **approval
  backlog** and per-pod request rate through a Prometheus adapter (S6,
  `docs/autoscaling.md`).
- **Role → tool matrix, per tenant** (S8) — a default table in the policy plus
  per-tenant overrides that replace it per role; the agent offers only the
  permitted tools (asked for the caller's tenant) and refuses deterministically
  otherwise; the tool server enforces (`docs/roles-and-tools.md`).
- **A Roles & tools page** in the UI, driven by the policy, showing the caller's
  own tenant's matrix.
- **Honest failure reporting** — an unreachable model, an unparseable reply and a
  bad choice are now distinct messages (S13), and the gateway no longer serves an
  expired SVID (S15).
- **Durable identity and data** — SPIRE's registry lives in Postgres with its keys
  on a PVC (S1), and the demo database is on a PVC (S3), so restarting either pod
  no longer resets the platform ([`docs/data-stores.md`](docs/data-stores.md)).
- **The identity tier can be a failover pair (S1, completed)** — the KeyManager is
  switchable: `disk` by default, `aws_kms` when a shared CA is needed, with the
  credential passed as a profile that assumes a role whose only power is the KMS
  actions it needs. Exercised against a live AWS KMS: two replicas serving one trust
  bundle, and after deleting a replica a workload fetched a fresh SVID with no
  workload restarted (`docs/ha.md`).
- **Self-healing** — every container has a liveness probe (S16), so a *hung*
  process is restarted rather than reported forever. Verified by hanging fifteen of
  them and watching each recover; the gateway needed a health-only listener, because
  an mTLS-only service cannot be checked by a kubelet that has no SVID.

## Immediate next task

Phases 1–3 are complete, every threat is addressed, and **every slice except S30
is done (S1–S29, S31–S45)**. The 15 enhancement items are implemented (S27,
S33–S45; the live cloud-provider run S30 is the remaining item, blocked on a
provider key). One loose end:

- **S1-KMS** — SPIRE's KMS KeyManager is off by default. It is one line in `.env`,
  verified against a live key, and documented in [`docs/ha.md`](docs/ha.md) and Q12.
  No action unless you want HA identity on by default.

**Blocked on an operator decision / credential:**

- **S30 — a live cloud-provider run.** S17's one unchecked box; needs a real
  provider key. The in-cluster stub already covers the code path (and S33
  gateway redaction is covered by tests without one). Do not commit a key: set
  `LLM_API_KEY` in `.env` and use a local provider.

**S34 is closed** — Alertmanager is wired to Prometheus, and the rules include
`PodCrashLooping`, `SpireServerDown` and `SpireAgentNotReady` (kube-state-metrics,
restricted collectors). Verified on kind by tripping `PodCrashLooping` with a
throwaway crash-looping pod and seeing it in Alertmanager.

**S35 is closed** — the gateway exposes `agent_platform_gateway_*` counters on its
plaintext health listener (`/metrics` on 8081, plus `/healthz` only) and Prometheus
scrapes it per pod (kind) / via the `metrics` Service port (Helm).

**S36 is closed** — ADR-0016 and `docs/tls.md` name the leaf-key limit: CA/JWT/
realm signing keys are P-384 / ES384, but SPIRE 1.12.4's
`workload_x509_svid_key_type` only allows `rsa-2048` or `ec-p256`, so X.509-SVID
leaf keys stay EC P-256 until SPIRE adds a P-384 leaf type.

**S37 is closed** — ADR-0017: a second trusted agent identity
(`agent-specialist`, read-only tools) in policy + realm template + SPIRE
registration; `Delegation.actors` parses nested RFC 8693 `act` claims,
`actor_token` exchange and multi-workload verification added; tools sends the
chain to policy. A specialist pod is not deployed by default; an existing
cluster gets the new client from realm reconciliation (S42).

**S38 is closed** — approvals carry `expires_at` (default 1h); expired pending
approvals drop out of the queue, cannot be decided, and stop verifying (even if
approved before expiry); optional `APPROVAL_WEBHOOK_URL` notifies on create
(without tool args). API env/manifests, store/Postgres migrations, tests, operator
guide.

**S27 is closed** — the PII-to-cloud policy rule: a run that has read PII (or a
local-only tenant/tool) may not use a cloud model; the gateway reports local vs
cloud at `GET /v1/route` and the agent asks policy `model_decision` before each
call (ADR-0013, `docs/llm-gateway.md`). Adding it also found and fixed a fail-open:
a JSON `null` tenant bypassed the policy's tenant guards.

Recently closed: **the `demo-roles.sh` cold-start flakiness.** The login helpers in
the client scripts (`roles`, `demo`, `attack`, `role_tools`, `tenancy`) now use a
30s timeout and retry once on a timeout, and the admin/approval calls use 30s, so
the first call after a restart no longer loses the race.

Also closed: **the nested error message.** The API proxied the agent's error body
with `detail=resp.text`, so a guardrail refusal reached the console as
`Error: {"detail":"the task looks like ..."}`. `_agent_error` now extracts the
agent's own `detail`, so it reads as the sentence it is (also true of any other
agent error, not just the injection refusal).

Done, kept for the record:
 **S1** (SPIRE's registry is durable, and the KeyManager is
switchable with the KMS path verified against a live account), **S2** (Keycloak replicated against
Postgres), **S3** (a persistent Postgres volume), **S4** (Keycloak hardened —
no `start-dev`, no Trivy exception), **S5** (guardrails + evals,
`docs/guardrails-and-evals.md`), **S6** (custom-metric autoscaling), **S7** (SPIFFE
on every hop we own), **S7b** (TLS for the browser edge), **S8** (per-tenant role →
tool maps), **S9** (the sandbox keeps its own data), **S10** (the privacy view,
`docs/privacy.md`),
**S11** (SPIRE survives an API-server blip), **S12** (the agent survives a
Postgres restart), **S13** (stop blaming the model for infrastructure faults),
**S14** (the scripts pin their cluster context), **S15** (the gateway must not
serve an expired SVID), **S16** (a hung process restarts itself), **S18** (the
agent asks for a missing argument instead of refusing), **S19** (the agent
takes more than one bounded step), **S20** (the agent passes identifiers along
instead of inventing them), **S21** (a tool's own "no" is reported and
recorded, instead of a bare "allowed"), **S22** (what the loop keeps and
re-exposes is written down and accepted, not prevented), **S24** (a resumed
approval issues one refund, not two — the verified approval id is the idempotency
key, threaded through the tools to the backend), **S25** (a cross-page search box on
every docs page, backed by a generated index that CI rebuilds and checks), and
**S17** (the provider-agnostic path finished — the model is forwarded, the JSON hint
is strippable, an in-cluster stub exercises it, and the PII/cloud decision is
ADR-0013), **S23** (an admission denylist the api serves, checked at every hop we
own, plus `revoke-workload.sh` for the SPIRE entry, Keycloak client and pods), and
**S26** (`decommission-workload.sh` reaps a retired workload's SPIRE entry and
Keycloak client), and **S29** (`REVOCATION_FAIL_CLOSED=1` refuses when the denylist
is unavailable; a revoked agent's run names the revocation, `cause=revoked`), **S31**
(the docs search stems, ranks with phrase/title bonuses, and highlights), and **S28**
(the tool server exchanges the user's token for a vendor-audienced one — the vendor
sees the user, ADR-0014), and **S32** (signing keys at P-384 / ES384 — SPIRE's CA
and JWT signer, Keycloak's realm, an ES384-only verifier allowlist, and P-384 test
keys with no `nosemgrep` notes; ADR-0016).

## The repository is public

- **No secrets, ever.** `.env` is gitignored and generated; the realm is rendered
  from `realm.json.tmpl`; CI fails if `.env` is tracked, and gitleaks scans the
  tree and the full history (`./scripts/scan-secrets.sh`). The demo passwords and
  the trust domain (`acme.com`) are documentation, not credentials.
- **Everything here is synthetic.** No real customer data, no card data — see
  [`docs/data-handling.md`](docs/data-handling.md).
- **Security reports** go through GitHub's *Report a vulnerability* (private
  advisory), never a public issue — see [`SECURITY.md`](SECURITY.md).
- **Contributions** follow [`CONTRIBUTING.md`](CONTRIBUTING.md); `main` is
  branch-protected.
- The docs are written to be read by strangers: they explain the *why*, name the
  trade-offs, and mark what is deliberately **not** implemented.

## Decisions made

Recorded as ADRs in [`docs/decisions/`](docs/decisions/):

- ADR-0001 SPIFFE/SPIRE for workload identity
- ADR-0002 Keycloak Standard Token Exchange V2 (+ `jti` plugin, no-cache agent)
- ADR-0003 OPA policy: allow / deny / require-approval
- ADR-0004 LangGraph for the stateful agent and human-in-the-loop
- ADR-0005 MCP as the tool boundary
- ADR-0006 Synthetic data only + PCI-aware scoping
- ADR-0007 Security baseline and repository governance
- ADR-0008 Documentation and handoff strategy
- ADR-0009 Provider-agnostic LLM + identity-authenticated gateway
- ADR-0010 Supply-chain signing with cosign (keyless Sigstore)
- ADR-0011 Self-service enrollment and role administration
- ADR-0012 Transport identity: SPIFFE for the workloads we own, the mesh for the rest
- ADR-0013 Provider-agnostic models and what a cloud model may see (cloud is opt-in; the per-tenant/tool rule is left to policy)
- ADR-0014 Downstream on-behalf-of: the tool server exchanges the user's token for a vendor-audienced one
- ADR-0015 Choosing a model: local-first, any OpenAI-compatible endpoint, or an in-cluster stub
- ADR-0016 Signing keys at P-384 / ES384 (CNSA 1.0 level, RFC 9151; a step toward post-quantum, not post-quantum)

## Governance (as configured)

- **`main` is branch-protected:** PR-only, 0 required approvals (the owner
  self-merges), no force-push, no deletions, linear history, conversation
  resolution, enforced for admins.
- **All 10 CI checks are required** on `main`, so a failing check blocks the merge:
  `app-tests, dependencies, helm, opa-tests, repo-checks, sast, sdk-tests,
  secrets, supply-chain, web-build`.
- **Commits are signed** (SSH) and GitHub-verified.

```sh
git switch -c feat/short-name
git push -u origin HEAD
gh pr create --fill
gh pr merge --squash --delete-branch     # linear history => squash/rebase only
```

## Known issues / gotchas

- **Keycloak is durable now** (S2): its realm and users live in Postgres, the
  realm is imported by a Job with `--override=false`, and `setup.sh` no longer
  recreates it — so accounts enrolled at runtime survive a re-run. Consequence,
  named on purpose: rotating a client secret in `.env` does **not** reach an
  existing realm. Delete the realm (or the `keycloak` database) and re-run to pick
  a new secret up.
- **Keycloak runs in production mode** (S4) from `docker/keycloak.Dockerfile`,
  which bakes `kc.sh build` so the server starts with `--optimized` and a read-only
  root filesystem. Its listener is HTTP on purpose: the mesh carries the mTLS
  in-cluster and the ingress owns the browser edge (S7b).
- **OPA bundle:** the files are mounted with `subPath`, which does not update in
  place — `setup.sh` restarts OPA after a new revision.
- **SPIRE's state is durable now** (S1): the registration registry lives in
  Postgres (a dedicated `spire` database and role) and the disk KeyManager's keys
  are on a PVC, so killing the server pod keeps the **same CA and the same
  entries** — no workload restart. Registration entries are still created **per
  attested agent**, or workloads on other nodes get no identity. Two replicas
  remain impossible without a shared KeyManager (a cloud KMS).
- **Postgres is on SPIRE's critical path** now: identity needs the database, so a
  Postgres outage stops new SVIDs. That is why production points `database.url` at
  a managed, HA database.
- **The trust bundle is *published*, not notified** (S11). SPIRE 1.12.4 writes
  the `spire-bundle` ConfigMap on a 30-second tick; a failure is logged and
  retried, never fatal. A cluster upgraded from the old Notifier still has its
  field ownership, so publishing fails with `Apply failed with 1 conflict` until
  the ConfigMap is recreated — `setup.sh` does that.
- **Postgres is durable now** (S3): its data is on a `PersistentVolumeClaim`, so
  approvals, checkpoints, gateway counters and the audit trail survive deleting
  the pod and a `setup.sh` re-run. The volume is node-local (kind's `local-path`),
  so the pod cannot be rescheduled to another node, and `./stop.sh --delete`
  removes it. Production points `database.url` at a managed database.
- **A hop must be named.** A machine call that presents no JWT-SVID is refused with
  `workload identity rejected` — that is the control, not a fault. The manifests set
  `WORKLOAD_AUDIENCE`; the SPIFFE port must also skip the mesh proxy
  (`skip-inbound/outbound-ports: "8443"`), or Linkerd terminates the connection and
  the peer's SVID never reaches the server.
- **The browser edge is an ingress, with a certificate we generate** (S7b). The CA
  lives in the gitignored `.edge/` and carries `basicConstraints` + `keyUsage`:
  without them curl accepts the chain and strict clients (Python/OpenSSL 3) refuse
  it — a mistake worth not repeating, and `tls-check.sh` now asserts it.
  The host reaches the **controller**, never the api — a fixed kind host-port
  mapping (`cluster.yaml`: host 8443 → the controller's HTTPS NodePort 30443,
  pinned by `setup.sh`), not a `port-forward`, so there is no process to keep
  alive and the URL survives a sleep or a closed terminal. The API's own listener
  is not exposed to the host. One residual remains: ingress→api:8080 is plaintext
  in-cluster, because the controller carries no sidecar.
- **A readiness probe is not a restart.** A hung process stays `Running` and never
  `Ready`: jaeger did exactly that for 31 hours, logging nothing, and `setup.sh`'s
  rollout gate could not finish until a human restarted it. Every container has a
  liveness probe now (S16), so this class of hang heals itself — but the thresholds
  are unhurried on purpose (a restart is not free), and a *too* eager one turns a
  slow start into a restart loop.
- **You cannot hang a container's PID 1 from inside it.** `kubectl exec <pod> --
  kill -STOP 1` is a no-op: signals to a PID-namespace init process from inside the
  namespace are discarded (the protection that stops a container killing itself),
  and the process stays in state `S`. To test a probe, signal from the node and pick
  the process by cgroup — the S16 verification script's approach. The first attempt
  at it "passed" by doing nothing at all.
- **Role changes lag** by up to one token lifetime (5 minutes).
- **The approval backlog is read from the store at scrape time**, not accumulated
  in the api process (S6). A gauge written per replica on change means only the
  replica that handled it moves, and `max()` across replicas then follows a stale
  queue — the api stayed at 5 replicas after the queue was drained until this was
  fixed. If you add a metric for an autoscaler, make it answer "what is true now",
  not "what did this process last see".
- **Prometheus scrapes the api per pod** (S6): the counters are per-process, so
  scraping through the Service round-robins between replicas and makes `rate()`
  meaningless — and a `Pods`-type HPA needs the `pod` label.
- **The gateway cannot be scraped.** It serves only mTLS with an SVID, and
  Prometheus holds no SVID — so it has no metrics endpoint to read and nothing to
  autoscale on beyond CPU. Giving it one is a design decision, not a config
  change: a listener for scraping, an SVID for Prometheus, or a signal derived
  from the audit stream it already sends to the api.
- **Every script pins its cluster.** `scripts/lib.sh` wraps `kubectl` with
  `--context kind-agent-platform` (override with `KUBE_CONTEXT`), and no script
  changes your active context any more. For bare `kubectl` against the demo
  cluster, set the context yourself.
- **Two replicas, two different pods.** `kubectl exec deploy/agent` and
  `kubectl logs deploy/agent` can land on different replicas, so an eval run and
  its logs appear to disagree. Name the pod
  (`get pods -l app=<name>`) when diagnosing.
- **The gateway restarts itself** to refresh its SVID, and the restart is derived
  from the certificate's own expiry — `gateway.svid_loaded` reports
  `expires_in_seconds` at startup. Invisible behind two replicas and a
  PodDisruptionBudget, but do not read a gateway restart as a crash.
- **A failed run says so.** The agent never substitutes a tool the role may not
  call; it reports that nothing was executed — and now says *why*: an unreachable
  model, an unparseable reply and a bad choice are different messages (S13).

## Key files map

| Path | What it is |
|---|---|
| `start.sh` / `status.sh` / `stop.sh` | one-command bring-up / check / stop |
| `SECURITY.md` | security invariants + private reporting |
| `CONTRIBUTING.md` | how to contribute |
| `docs/threat-model.md` | 11 threats, mitigations, and the test for each |
| `docs/roles-and-tools.md` | the role → tool matrix |
| `docs/guardrails-and-evals.md` | the agent's guardrails and the eval suite |
| `docs/privacy.md` | the PII tool, its approval gate, the access trail |
| `docs/tenancy.md` | tenant isolation, at every layer |
| `docs/tls.md` | transport security (SPIFFE + mesh + the browser edge) |
| `docs/ha.md`, `docs/autoscaling.md` | redundancy and scaling |
| `docs/llm-gateway.md` | the gateway, identity, rate/cost limits |
| `docs/data-stores.md` | durable state (Postgres) |
| `docs/operator-guide.md` | the runbook |
| `docs/real-world-adoption.md` | adoption guide + production checklist |
| `docs/roadmap.md` | phase checklist + backlog |
| `docs/decisions/` | ADRs 0001–0012 |
| `docs/guides/` | plain-language user guides |
| `docs/site/` | the living HTML pages — see "Living documentation" below |
| `docs/visualization/` | HTML diagrams — the 3D architecture (`index.html`), the real run in time (`run-in-time.html`), and the S7 transport plan |
| `scripts/` | setup, doctor, the model chooser, demo, repair, and the verification suites |

## Living documentation

`docs/site/` holds navigable pages that explain the platform **with the code that
does it**. They are not a snapshot and not a separate effort: they are part of
each slice, and the rule is the same one the rest of the repo follows — *if the
behaviour changed, the page that describes it changes in the same PR*.

| Page | Covers |
|---|---|
| `index.html` | The whole platform, plain language, twenty sections |
| `agent-flow.html` | The agent end to end: the graph, the prompt, the guardrails, the tool boundary, the interrupt, the policy decision — including the upgrade (S18–S19), marked built where it is built |
| `questions.html` | The questions asked while learning the platform, answered from the code: the user store, one agent, how approvals work, disk vs KMS, how to inspect every component (Q22), the SVID versus the Keycloak client_id (Q23), the four OAuth grants (Q24), why login is not a redirect (Q25), the jti on the client assertion vs X.509 (Q26), what runs in-cluster vs the host model (Q27), what the tool server sends downstream (Q28), and more |

There are no numbers in the list above and nothing to renumber: add a page, link
it from the one it extends, and it is part of the set.

**A `QA:` question is a request to document.** When the owner asks a question
prefixed `QA:`, answer it and append it to `questions.html` (next `qnum`, a nav
entry, the answer checked against the code or the running cluster) — the page is
the log. Cross-references between questions are **links** (`Q11` jumps to it), not
bare text, so a reader never has to scroll to find the question being cited — but
not inside a code block, where a comment stays literal. Then bump this file's
"Last updated" and the row below, because a session that ends mid-conversation
must not lose that the page moved.

Answered so far: the user store, one agent, approvals, disk vs KMS, RFC 8693,
MCP (Q15), admin-created users (Q16), the policy-as-code demo (Q17), the
Prometheus UI (Q18), silent token renewal (Q19), the agent lifecycle (Q20),
revoking a rogue agent (Q21), inspecting every component (Q22), the SVID versus
the Keycloak client_id (Q23), and the four OAuth grants with an inline-SVG flow
diagram each, plus the production authorization-code + PKCE flow for comparison
(Q24), why user login is the password grant rather than an OIDC redirect (Q25),
the JWT-SVID client assertion's `jti` — plus where X.509-SVID is still used (Q26),
that everything but the model runs in the cluster, drawn as a cluster/host boundary
picture (Q27), and that the tool server calls the simulated system tenant-scoped
with no JWT (Q28).

To read them:
```sh
python3 -m http.server 8081 --directory docs/site    # → http://localhost:8081
# or just open docs/site/index.html — no build, no CDN, no network
```

The 3D architecture stays at `docs/visualization/index.html` (the README and
`docs/overview.html` point there), but the server's root is `docs/site`, so a
relative link out of it 404s. `docs/site/visualization` is a **symlink** to
`../visualization`, which makes the page reachable from the served root at
`/visualization/index.html` — and still works from `file://` — without copying it.
The trip back is the same trick in reverse: the visualizations carry a `← Home`
link to `../index.html`, and `docs/index.html` is a **symlink** to
`site/index.html`, so it resolves both from the served root and from `file://`.

House rules for a page, enforced by `scripts/check-docs-pages.py` (runs in CI):

- **Self-contained.** No build step, no CDN, no fonts to fetch; it must work from
  `file://`. CSS/JS are inline except a shared, same-directory asset where that
  earns its keep: the cross-page search uses `docs/site/search-index.js`
  (generated, never hand-edited) and `docs/site/docs-search.js`. `fetch()` is not
  an option here — it is blocked on `file://` — which is why the index is a
  committed script. Every page must carry the widget (the checker enforces it),
  and the index is built recursively over `docs/site/` (symlinked dirs skipped).
- **Quoted code is quoted.** A code block whose caption names a file must match
  that file line for line. A block that is a sketch must say *illustrative* or
  *commands* in its caption — so a reader can always tell code from a sketch, and
  a sketch cannot drift into looking like code.
- **Cross-linked.** A new page links back to the page it extends, and that page
  links forward to it.
- **The state stays true.** `index.html`'s slice table must list every slice the
  backlog marks done — the checker fails if a done slice is missing from it (or a
  listed one is not done). This is the one prose bit it can verify; the rest of the
  pages' prose is on the author, so re-read the page a change touches.
- **Same visual language.** Dark by default, light one attribute away; sidebar +
  scroll-spy + filter + copy; print styles that drop the chrome.
- **The check can fail.** Before trusting it, break a nav link and a quoted line
  and watch it complain — the same discipline the other suites follow.

## How to verify

```sh
./scripts/scan-secrets.sh      # expect: no leaks in tree or history
./status.sh                    # expect: cluster up, pods ready, the URL
python3 scripts/check-docs-pages.py   # expect: pages consistent, quoted lines match
# the pre-commit hook, self-tested (the literal below is not secret-shaped):
printf 'LLM_API_KEY=sk-%s\n' "$(printf 'A%.0s' $(seq 1 24))" > t.txt
git add t.txt && .githooks/pre-commit; echo "exit=$? (expect 1)"; git reset -q t.txt; rm -f t.txt
```
