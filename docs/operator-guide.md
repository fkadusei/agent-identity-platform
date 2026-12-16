# Operator guide

The runbook for running the platform: bring it up, keep it healthy, change
things safely, and respond when something goes wrong. It assumes you have read
[`real-world-adoption.md`](real-world-adoption.md) and
[`threat-model.md`](threat-model.md).

## 1. The shape of the system

Everything runs in the `agent-platform` namespace.

| Component | What it is | How it authenticates |
| --- | --- | --- |
| `api` | FastAPI: login/enroll/admin, tasks, approvals, audit; also serves the UI | verifies tokens (`aud=mcp-tools`) |
| `tools` | policy enforcement point (the MCP tool servers) | delegated token (`aud=mcp-tools`, `azp`=agent) |
| `agent` | LangGraph runtime (holds no credentials) | user token → RFC 8693 exchange |
| `gateway` | the only component that talks to a model provider | **SPIFFE mTLS** (client SVID required) |
| `opa` | policy decisions | in-cluster, fail-closed |
| `keycloak` | identity, token exchange, user administration | — |
| `spire-server` / `spire-agent` | workload identity (SVIDs) | — |
| `otel-collector` / `jaeger` | traces | — |

Two facts drive most operations: **workload identity is short-lived** (SVIDs are
fetched, never stored) and **policy fails closed** (if OPA is unreachable, the
answer is deny).

## 2. Bring-up

```bash
./scripts/doctor.sh            # tools, Docker, port 8443, and the model — say what is missing
./scripts/install-hooks.sh     # once: enable the secret-guard pre-commit hook
./scripts/setup.sh             # build images, create the cluster, deploy everything
```

No model is required: with no Ollama, `setup.sh` points the gateway at the
in-cluster test double so the demo still runs. Choose later with
`./scripts/use-model.sh` — local (Ollama), any OpenAI-compatible hosted
provider, or the stub (see [`llm-gateway.md`](llm-gateway.md)).

`setup.sh` is gated — it will not report success until:

1. the kind cluster exists and the images are loaded;
2. SPIRE is up and the agent is attested;
3. the realm is rendered from `.env` and imported;
4. OPA is serving the policy bundle (it prints the revision);
5. the collector and Jaeger are ready;
6. api/tools/agent/gateway are rolled out and ready;
7. **the browser edge answers over https with a certificate from our own CA**
   (fetched from outside the cluster, verified rather than skipped);
8. **the agent pod can fetch its JWT-SVID** (a live identity smoke test).

If any gate fails, fix that and re-run — it is idempotent.

Verify by hand:

```bash
kubectl -n agent-platform get pods
./start.sh                              # brings the https edge up and prints the URL

# The recipes below use these two. The edge's certificate is *verified*, with
# the CA setup.sh generated — never `-k`, which would verify nothing.
API=https://localhost:8443
CA=.edge/ca.crt
curl -s --cacert $CA $API/healthz          # {"ok":true}
curl -s --cacert $CA $API/auth/config      # signup toggle + agent SPIFFE ID
./scripts/demo.sh                       # happy path + approval flow
./scripts/attack-tests.sh               # all six attacks blocked
```

### Reach it from another machine (a second host on the LAN)

By default the edge is published **host-only**, so another computer cannot reach
it. To let one in — a Windows or Linux box, or a VM standing in for one:

The certificate's name is `agent-platform.local`, and **nothing resolves it for
you** — add a hosts entry on whichever machine is browsing. On *this* host, point
it at loopback so the name works locally too (the default `localhost:8443` keeps
working either way):

```
# macOS/Linux: /etc/hosts    Windows: C:\Windows\System32\drivers\etc\hosts
127.0.0.1   agent-platform.local
```

On a client, point the same name at this host's LAN IP instead (step 2 below).

```bash
# 1. Publish the edge on every interface. The host port is fixed in cluster.yaml
#    (listenAddress 127.0.0.1, host-only). Change it to 0.0.0.0 and recreate the
#    cluster once — a kind port mapping is set at creation, so there is no
#    per-run switch (and no forward to restart):
#      edit deploy/kind/cluster.yaml -> listenAddress: "0.0.0.0"
#      ./stop.sh --delete && ./scripts/setup.sh

# 2. On the client, point the certificate's name at this host. The leaf covers
#    localhost and agent-platform.local (setup.sh), so use the latter — the
#    ingress routes it to the same api.
#      Windows: C:\Windows\System32\drivers\etc\hosts   (edit as Administrator)
#      Linux:   /etc/hosts
#        <this-host-ip>   agent-platform.local

# 3. Trust the edge CA on the client. It is gitignored, so copy it over:
#      Windows: import .edge/ca.crt into "Trusted Root Certification Authorities"
#      Linux:   sudo cp ca.crt /usr/local/share/ca-certificates/agent-platform-edge-ca.crt
#               sudo update-ca-certificates
#      curl (any OS):  curl --cacert ca.crt https://agent-platform.local:8443/healthz
```

Then open **https://agent-platform.local:8443**.

- **Do not use the IP in a browser.** The certificate's SAN has no IP, so TLS
  fails; use the name, or add the IP to `subjectAltName` in `setup.sh` and
  regenerate.
- **Open the firewall** on the host running the cluster (macOS: System Settings →
  Network → Firewall; Linux: `sudo ufw allow 8443/tcp`).
- **A browser that still says `DNS_PROBE_POSSIBLE`** cached the failure before the
  hosts entry existed: flush DNS (macOS: `sudo dscacheutil -flushcache; sudo
  killall -HUP mDNSResponder`) and clear the browser's host cache
  (`chrome://net-internals/#dns` → *Clear host cache*), or restart it.
- **A VM as the client:** in NAT mode the host is reachable at `10.0.2.2`
  (VirtualBox) or the VMnet gateway (VMware); in **bridged** mode the VM has its
  own LAN IP and sees the host directly.
- **The app runs inside the VM:** use bridged networking so the VM has a LAN IP,
  or add a hypervisor port-forward (host 8443 → guest 8443) when on NAT.
- **The docs link in the app** is `http://localhost:8081/index.html`, which on a
  remote client means *its* localhost. Serve the docs on all interfaces
  (`python3 -m http.server 8081 --bind 0.0.0.0 --directory docs/site`) and change
  the link to this host's name if you want them reachable remotely.
- Everything is synthetic; a LAN user signs in with the demo accounts.

## 3. Routine health checks

```bash
# everything ready?
kubectl -n agent-platform get pods
kubectl -n agent-platform get pods \
  -o jsonpath='{range .items[*]}{.metadata.name}{"\t"}{.status.conditions[?(@.type=="Ready")].status}{"\n"}{end}'

# policy engine alive?  ({} == healthy)
kubectl -n agent-platform exec deploy/tools -- \
  python -c "import httpx; print(httpx.get('http://opa:8181/health').json())"

# which policy revision is live?
kubectl -n agent-platform exec deploy/tools -- \
  python -c "import httpx,json; print(httpx.get('http://opa:8181/v1/data/agentnhi/authz/policy_version').json())"

# recent decisions (structured)
kubectl -n agent-platform logs deploy/opa --tail=20 | grep decision_id

# durable state reachable?
kubectl -n agent-platform exec deploy/api -- python -c \
  "import os,psycopg; print(psycopg.connect(os.environ['DATABASE_URL']).execute('select 1').fetchone())"
```

What to watch over time:

| Signal | Where | Alert when |
| --- | --- | --- |
| OPA reachable | `/health` | any failure (traffic is being denied) |
| Failed span exports | collector `:8888` | `rate(otelcol_exporter_send_failed_spans[5m]) > 0` |
| Login failures | API logs `auth.login_failed` | a sustained spike |
| Policy denials | audit stream `tool.denied` | an unusual spike for one user/agent |
| Approval backlog | `/approvals?status=pending` | oldest pending age grows |
| Pod restarts | `kubectl get pods` | `RESTARTS` climbing |

## 4. Common operations

### Onboard a user, grant a role

See [`enrollment-and-roles.md`](enrollment-and-roles.md). Via the API:

```bash
TOKEN=$(curl -s --cacert $CA $API/auth/login -H 'content-type: application/json' \
  -d '{"username":"admin","password":"admin123"}' \
  | python3 -c 'import sys,json;print(json.load(sys.stdin)["access_token"])')

# self-service: a user enrolls themselves and starts with no roles
#   POST /enroll
# admin: find them, then grant a role
curl -s --cacert $CA $API/admin/users -H "authorization: Bearer $TOKEN"
curl -s --cacert $CA -X POST $API/admin/users/<id>/roles \
  -H "authorization: Bearer $TOKEN" -H 'content-type: application/json' \
  -d '{"role":"support_rep"}'
```

### Offboard / kill switch

```bash
# disable (immediate: no new tokens; existing ones live <= 5 min)
curl -s --cacert $CA -X POST $API/admin/users/<id>/enabled \
  -H "authorization: Bearer $TOKEN" -H 'content-type: application/json' \
  -d '{"enabled":false}'

# revoke a specific role
curl -s --cacert $CA -X DELETE $API/admin/users/<id>/roles/manager \
  -H "authorization: Bearer $TOKEN"
```

### Approvals that expire, and notifications (S38)

A pending approval is valid for `APPROVAL_TTL_SECONDS` (default **3600**, one
hour); once past `expires_at` it leaves the pending queue (`status: "expired"`),
cannot be approved or denied, and never verifies — an approval that was granted
but has since expired also stops verifying, so an old approval cannot be replayed
later. `GET /approvals` and `POST /approvals` include `expires_at` and `expired`.

To tell approvers out of band, set `APPROVAL_WEBHOOK_URL` (the API POSTs a small
JSON notice — approval id, tool, user, tenant, reason, expiry; never the tool
arguments) and the API records `approval.notified` / `approval.notify_failed`:

```bash
kubectl -n agent-platform create secret generic approval-webhook \
  --from-literal=url=https://hooks.example/approvals
kubectl -n agent-platform rollout restart deploy/api
```

A dead webhook never blocks an approval (best-effort, 3s timeout). The
`ApprovalBacklog` alert in [`observability.md`](observability.md) still catches a
queue nobody is draining.

### Rotate a secret

Client secrets and the admin service-account secret live in the gitignored
`.env` (see [`secrets.md`](secrets.md)).

```bash
# rotate everything, or edit a single value in .env
rm .env
./scripts/setup.sh
```

> **What survives, and what does not.** Keycloak's realm and users live in
> Postgres now, and the realm is imported by a Job with `--override=false`, so
> accounts enrolled at runtime **survive** a `setup.sh` re-run (S2). A *new*
> client secret or client setting in `.env` / `realm.json.tmpl` now reaches an
> existing realm through the reconciliation step (S42, below); realm **roles** and
> **key providers** are not reconciled and still need a re-import. In production
> you rotate in the secret manager and restart consumers, without touching the
> realm.

### Reconcile the realm (clients and mappers) (S42)

`setup.sh` runs this after the services are ready, and you can run it on its own:

```bash
./scripts/reconcile-realm.sh
# {"clients_created": [...], "clients_updated": [...], "mappers_created": [...], "mappers_updated": [...]}
```

It compares the rendered realm template with the live realm through the
`platform-admin` service account (`manage-clients`) and:

- **creates** a missing client (e.g. S37's `agent-specialist` on an older cluster);
- **updates** a client whose settings, attributes, protocol mappers or secret
  differ from the template (a rotated client secret in `.env` now lands without
  deleting the realm);
- **leaves** users, extra clients/mappers, realm roles and key providers alone —
  a new realm **role** or a realm **signing-key** change still needs the re-import
  (delete the realm and re-run), as named in ADR-0016.

Idempotent: a second run reports four empty lists. The module is
`app/api/realm_reconcile.py`, executed in the API pod with the rendered JSON on
stdin.

### Roll out a key-size change (P-384 / ES384)

The signing keys are P-384 ([ADR-0016](decisions/ADR-0016-key-sizes-p384.md)).
Moving an existing cluster is a **CA change**, not a config reload:

```bash
# the demo path: a clean rebuild is the simplest correct move
./stop.sh --delete && ./scripts/setup.sh
```

On a long-lived cluster, reset SPIRE's datastore/PVC (or wait out the 1h
X.509-SVID TTL) and restart the workloads so they fetch fresh SVIDs; confirm the
published bundle is P-384 with `spire-server bundle show`. Keycloak's import is
`--override=false`, so a realm signing-key change needs a re-import — delete the
realm (or the `keycloak` database) and re-run `setup.sh`, the same trade-off as a
rotated client secret. Verify with `./scripts/tls-check.sh` and a token header of
`ES384`.

### Roll out a policy change

See [`policy-lifecycle.md`](policy-lifecycle.md).

```bash
POLICY_REVISION=<new> ./scripts/build-bundle.sh    # version the bundle
./scripts/sign-bundle.sh                            # sign it (keyless in CI)
./scripts/setup.sh                                  # re-applies the bundle to OPA
```

Every decision from then on reports the new revision (in the decision, the audit
event, the trace span and OPA's decision logs). **Roll back** by re-applying the
previous revision's bundle and restarting OPA.

### Backup and restore verification (S44)

```bash
./scripts/backup.sh                  # dumps agent_platform, spire, keycloak -> backups/<timestamp>/
./scripts/restore-check.sh           # fresh backup -> restore temp DBs -> compare every table
./scripts/restore-check.sh backups/<timestamp>   # verify an existing backup
```

`backup.sh` runs `pg_dump` inside the Postgres pod and writes a `manifest.json`
with the SHA-256 of each dump. `restore-check.sh` verifies those checksums,
restores each dump into a **temporary database** on the same server, compares
every user table's row count and content digest with the live database, then
drops the temporary databases (always, including on failure). It exits non-zero
on any missing/corrupt dump or any mismatch.

What it covers: the logical backup/restore path for all three platform
databases — approvals, audit (including its hash chain), checkpoints,
revocations, LLM counters, the SPIRE registry, Keycloak users/roles/realm.
**Residual:** it restores on the same Postgres server, so it does not test losing
the server/host; for disaster recovery keep a copy off the host/PVC (a managed
Postgres backup or the `backups/` directory copied elsewhere). Dumps are
gitignored (`/backups/`).

### SPIRE agent self-healing (S43)

A SPIRE agent caches its own SVID in `/run/spire/data/agent-data.json` (an
emptyDir). After a server CA rotation that cache can be stale, and
`spire-agent healthcheck` still reports healthy because the socket is being
served — that was the 2026-11-19 outage, which needed a manual pod delete
(`repair-spire.sh`). Since S43 the agent image has two small binaries:

- `agent-probe` is the **liveness and readiness probe**: it checks the Workload
  API socket exists, the cached agent SVID is present and not expiring within a
  minute, and it chains to the current `/run/spire/bundle/bundle.crt`. A failure
  marks the pod not-ready and (after three failures) restarts the container.
- `agent-entrypoint` runs as PID 1: on every container start it waits briefly for
  the trust-bundle ConfigMap to land (up to 90s at bring-up), clears the data
  directory and any stale socket, then starts `spire-agent` (forwarding signals),
  so a restart re-attests from scratch instead of reusing the stale state.

`SpireAgentNotReady` and `PodCrashLooping` alerts (S34) watch the same thing
from outside. `repair-spire.sh` is still there for the app tier and for forcing
a fresh agent pod.

### Verify and export the audit trail (S39)

Every audit record is sealed into a per-tenant **hash chain**: `seq` (1, 2, …),
`prev_hash`, and `hash = SHA-256(seq + "\n" + prev_hash + "\n" + canonical JSON
of the record without those three fields)`. Editing a stored record, or removing
one from the middle, breaks the chain.

```bash
# recompute your tenant's chain
curl -s --cacert $CA $API/audit/verify -H "authorization: Bearer $TOKEN"
# {"ok":true,"checked":42,"head_seq":42,"head_hash":"…"}

# export oldest-first for offline verification (JSON Lines default, or CSV)
curl -s --cacert $CA "$API/audit/export?format=jsonl" -H "authorization: Bearer $TOKEN" \
  -o audit-acme.jsonl
```

Keep `head_hash` (or the exported head) somewhere outside the database if you
want to detect a wholesale rewrite of the tail; the chain detects edits and
deletions inside the trail. The in-memory demo store is bounded (keeps the last
500 records), so `verified` there reports `truncated: true` and starts from the
oldest retained record; Postgres retains the whole chain from `seq = 1`.

### Sign images / the bundle

See [`supply-chain.md`](supply-chain.md). Keyless in CI on a `v*` tag; the
Kyverno policy admits only images signed by the release workflow identity.

## 5. Incident response

**A. Compromised user account**

```bash
# 1. cut access now
curl -s --cacert $CA -X POST $API/admin/users/<id>/enabled \
  -H "authorization: Bearer $TOKEN" -H 'content-type: application/json' -d '{"enabled":false}'
# 2. revoke roles (manager, privacy, platform_admin first)
# 3. reset the password (Admin tab, or POST /admin/users/<id>/password)
# 4. review what they did
curl -s --cacert $CA $API/audit | python3 -c 'import sys,json;print([e for e in json.load(sys.stdin) if e.get("sub")=="<username>"])'
# 5. follow their calls in Jaeger (filter spans by sub=<username>)
```

**B. Compromised or rogue workload**

One command, and the identity is refused at every hop we own **immediately** —
before its SVID expires (S23; see [`revocation.md`](revocation.md)):

```bash
./scripts/revoke-workload.sh spiffe://acme.com/ns/agent-platform/sa/agent --reason "gone rogue"
```

It does four things, in order of immediacy: the **api denylist** (refused at
admission now), the **SPIRE registration entry** (no new SVIDs), the **Keycloak
client** (no new token exchanges), and the **pods** (the held SVID stops being
presented). The underlying steps, if you prefer to run them by hand:

```bash
SPIRE="kubectl -n agent-platform exec spire-server-0 -- /opt/spire/bin/spire-server"
SOCKET=/run/spire/server/private/api.sock
$SPIRE entry show  -socketPath $SOCKET -spiffeID <spiffe-id>
$SPIRE entry delete -socketPath $SOCKET -entryID <entry-id>
kubectl -n agent-platform delete pod -l app=<workload>
```

Undo the denylist entry with `--restore`; re-run `./scripts/setup.sh` to
re-register the SPIRE entry and re-enable the Keycloak client. `scripts/revocation-tests.sh`
proves the refusal is immediate and reversible.

**Retiring the workload for good** — remove its registrations rather than leaving them
(S26):

```bash
./scripts/decommission-workload.sh spiffe://acme.com/ns/agent-platform/sa/agent
```

It deletes the SPIRE entry and the Keycloak client and clears the denylist, then prints
the static references (`ALLOWED_WORKLOADS`, the policy's `is_trusted`) a human must edit.
`scripts/reaping-tests.sh` proves both registries are reaped.

**C. Leaked client secret or admin credential**

Rotate (§4). A client secret lives inside the realm, and the import never
overwrites it — so delete the realm (or the `keycloak` database) and re-run for the
new value to take effect.

**D. Policy engine down**

`tools` **fails closed**: with OPA unreachable, every tool call is denied and
audited as `policy.unavailable`. This is intended, not an outage of policy — it
is policy working. Recover by restoring OPA (the bundle is a ConfigMap):

```bash
kubectl -n agent-platform get pods -l app=opa
kubectl -n agent-platform rollout restart deploy/opa
```

**E. Bad policy shipped**

Roll back to the previous bundle revision (§4). The revision stamped in every
decision tells you exactly what you rolled back from.

**F. Model provider / gateway down**

The `agent` reaches the model only through `gateway`, so tasks fail while the
gateway or provider is unavailable. Check `kubectl -n agent-platform logs
deploy/gateway`; a client without a valid SVID cannot even connect.

## 6. Observability and alerting

- **Traces** — Jaeger: `kubectl -n agent-platform port-forward svc/jaeger 16686:16686`, or `./scripts/show-trace.sh`. Every trace carries the identity on its `policy.decision` span (`spiffe_id`, `sub`, `tool`, `decision`).
- **Provenance** — `./scripts/check-images.sh` compares the git revision stamped into
  each running container with `HEAD`, and fails if a pod is on an older build. Worth
  running after any change you intend to verify: with a reused `:demo` tag and
  `imagePullPolicy: IfNotPresent`, a rollout can look successful while an old pod — or
  a terminating one — is still serving, and "it works on kind" then means nothing.
- **Transport** — `./scripts/tls-check.sh` reports every in-cluster edge and fails if any is not mTLS (see [`tls.md`](tls.md)).
- **Redundancy** — `./scripts/ha-check.sh` shows the replicas' spread and the PodDisruptionBudgets, then evicts a replica to prove the service survives (see [`ha.md`](ha.md)).
- **Metrics** — Prometheus scrapes the API and gateway (`/metrics`, per pod), the
  collector, OPA, kube-state-metrics and Alertmanager. Platform counters: logins,
  policy decisions (from the audit stream), approval backlog, request rates; gateway
  counters: model requests by outcome, tokens, provider latency, redactions.
- **Alerts** — Prometheus sends its rules to Alertmanager (`kubectl -n agent-platform
  port-forward svc/alertmanager 9093:9093`); the default receivers are placeholders
  (visible in the UI/API) until a webhook/Slack/PagerDuty receiver is set in the
  `alertmanager-config` ConfigMap. `PodCrashLooping`, `SpireServerDown` and
  `SpireAgentNotReady` are the identity-tier tripwires; see
  [`observability.md`](observability.md#alerts-and-routing).
- **Dashboard** — Grafana: `kubectl -n agent-platform port-forward svc/grafana 3000:3000` (the "Agent Identity Platform" dashboard is provisioned).
- **Audit** — `GET /audit` (also shown in the UI's Audit tab) is the record of who did what, on whose behalf, and why.

These rules are **loaded** by Prometheus from the `prometheus-rules` ConfigMap
(`deploy/kind/manifests/observability/prometheus-rules.yaml`) and routed to
Alertmanager (`alerting.yaml`); the scrape targets are in `prometheus.yaml`.
The snippet below is the original subset; the loaded file also has
`PodCrashLooping`, `SpireServerDown` and `SpireAgentNotReady`:

```yaml
groups:
  - name: agent-platform
    rules:
      - alert: ApiDown
        expr: up{job="api"} == 0
        for: 5m
        labels: { severity: critical }
        annotations:
          summary: "The API is not scrapeable — every replica is down or unready"
      - alert: TargetDown
        expr: up == 0
        for: 10m
        labels: { severity: warning }
        annotations:
          summary: "A scrape target is down ({{ $labels.job }})"
      - alert: TraceExportFailing
        expr: rate(otelcol_exporter_send_failed_spans[5m]) > 0
        for: 10m
        labels: { severity: warning }
        annotations:
          summary: "Traces are failing to export — observability gap"
      - alert: NoTracesFlowing
        expr: rate(otelcol_exporter_sent_spans[10m]) == 0
        for: 15m
        labels: { severity: warning }
        annotations:
          summary: "No spans exported — is traffic reaching the services?"
      - alert: LoginFailureSpike
        expr: rate(agent_platform_logins_total{result="failed"}[5m]) > 0.2
        for: 10m
        labels: { severity: warning }
        annotations:
          summary: "Elevated login failures — possible credential stuffing"
      - alert: PolicyDenialSpike
        expr: rate(agent_platform_audit_events_total{event="tool.denied"}[5m]) > 0.5
        for: 10m
        labels: { severity: warning }
        annotations:
          summary: "Policy denials spiking — a misbehaving agent or a bad policy?"
      - alert: ApprovalBacklog
        expr: agent_platform_approvals_pending > 10
        for: 30m
        labels: { severity: warning }
        annotations:
          summary: "Approvals are piling up — is anyone on call?"
```

`ApiDown` is the one that matters for an outage: it fires when the whole app
tier is unreachable — for example the SPIRE agent lost its SVID — so you hear
about it before a user does.

## 7. Troubleshooting

| Symptom | Likely cause | Fix |
| --- | --- | --- |
| The app tier is in `CrashLoopBackOff` and the logs say `SPIFFE socket ... does not exist` | the SPIRE agent's cached SVID is stale after a CA rotation (since S43 the agent probe detects this and restarts the container with a wiped data dir, so it should self-heal) | wait for the `spire-agent` pod to become ready; if it does not, `./scripts/repair-spire.sh` |
| Login returns `502 login failed` | the realm's client secret and `.env` have drifted — a rotated secret has not reached the realm | `./scripts/reconcile-realm.sh` (updates the client secret from the template); if that fails, delete the realm or the `keycloak` database and re-run `setup.sh` |
| `invalid token: Not enough segments` | client sent a malformed/absent token | re-login; check the UI is current (rebuild the API image) |
| `Failed to fetch` in the browser | the edge is unreachable — the cluster is stopped, or the ingress controller is down | `./start.sh` (the edge is a fixed host port to the **ingress**, not the API, so there is no forward to restart). In dev, `npm run dev` proxies to `localhost:8080`, so port-forward the api yourself: `kubectl -n agent-platform port-forward svc/api 8080:8080 &` |
| The browser warns the certificate is not trusted | it is ours, not a public CA's | import `.edge/ca.crt` (generated by `setup.sh`, gitignored); on the command line use `--cacert .edge/ca.crt` |
| The edge is "not configured (no `.edge/ca.crt`)" | the cluster predates S7b, or `.edge/` was deleted | re-run `./scripts/setup.sh` — it installs the ingress and regenerates the certificate |
| A client rejects the edge certificate: `CA cert does not include key usage extension` | the CA was generated without `basicConstraints`/`keyUsage` — some clients (curl) accept it, strict ones (Python/OpenSSL 3) do not | `rm -rf .edge` and re-run `setup.sh`; `tls-check.sh` asserts the extensions |
| OPA pod `CrashLoopBackOff`, `manifest roots … do not permit` | the bundle ConfigMap's `..data` dir was scanned | bundle files are mounted individually — re-apply `deploy/kind/manifests/opa/` |
| `Account is not fully set up` on login | Keycloak user profile requires first/last name | the API defaults names on create; for old users, set them in Admin |
| Tools return `policy unavailable — denying` | OPA unreachable (fail-closed) | restore OPA (§5D) |
| `no attested SPIRE agent found` | agent not attested yet | re-run `setup.sh`; check `spire-agent` logs |
| SPIRE logs `Failed to publish bundle` | the bundle publisher cannot apply the ConfigMap — API server unreachable, or a field-ownership conflict left by the old Notifier | **not fatal**: it retries every 30s (S11). Check the RBAC on `configmaps` and who owns `spire-bundle`; recreate the ConfigMap to clear a legacy owner (`setup.sh` does) |
| Agents `CrashLoopBackOff`, `certificate signed by unknown authority` | the CA changed under them — a wiped `spire-server-data` volume, or a replaced datastore | recreate the agent pods (they cache the bundle in their own `data_dir`). S1 made the CA survive a server restart, so this should no longer start on its own |
| No new SVIDs; SPIRE logs datastore errors | SPIRE's registry is in Postgres (S1), so the database is now on identity's critical path | restore Postgres first; if the password was rotated, check the `spire` role against `SPIRE_DB_PASSWORD` in `.env` and re-run `setup.sh` |
| Enrolled user vanished | the realm was deleted or re-imported with `--override=true` | they are durable now (S2) — restore from a database backup if this was not deliberate |
| Keycloak `CrashLoopBackOff`, mentions re-augmentation or a build mismatch | a build-time option changed, and `--optimized` refuses to start against the baked image | rebuild `docker/keycloak.Dockerfile` and re-run `setup.sh`; the build-time options are in that file, the runtime ones in `keycloak-env.yaml` |
| The realm import Job failed | the database is unreachable, or the realm ConfigMap is missing | `kubectl -n agent-platform logs job/keycloak-import`; re-run `setup.sh` |
| Approvals/runs vanish on restart | `DATABASE_URL` not set (in-memory stores) | set `DATABASE_URL` (see [`data-stores.md`](data-stores.md)) |
| Postgres pod `Pending` after a node is replaced, or its data is gone | the demo's PVC uses kind's `local-path`, which is node-local and cannot follow the pod | restore the node, or delete `pvc/postgres-data` to start fresh (losing the data). Production uses managed storage — S3 in [`backlog.md`](backlog.md) |
| An edge is not `SECURED` in `tls-check.sh` | the pod is not mesh-injected | annotate the namespace (`linkerd.io/inject=enabled`) and restart the deployment |
| A component is `Running` but never `Ready`, and its UI is dead | a **hung** process — a readiness probe is a signal, not a restart | should not linger since S16: every container has a liveness probe and the kubelet restarts it (~60s of silence for a stateless service, ~2min for Postgres). If it does not, check the probe (`kubectl describe pod`) and whether the image predates S16 |
| The api's HPA shows `<unknown>` for a custom metric, or stops scaling | prometheus-adapter or Prometheus is unreachable — and while one metric is unreadable the HPA scales on **none** of them | `kubectl -n agent-platform logs deploy/prometheus-adapter`; `kubectl get apiservice v1beta1.custom.metrics.k8s.io v1beta1.external.metrics.k8s.io`; `kubectl get --raw "/apis/external.metrics.k8s.io/v1beta1/namespaces/agent-platform/approvals_pending"` |
| A queue depth looks wrong (e.g. the backlog never falls) | the gauge is per replica and only the replica that handled the change moved | should not recur since S6 — `/metrics` reads the store at scrape time; if it does, check that every replica runs the current image |
| An agent gets `429` from the gateway | it hit its rate or token budget | raise `LLM_RATE_LIMIT_PER_MINUTE` / `LLM_TOKEN_BUDGET_PER_DAY`, or check `llm.limited` in the audit ([`llm-gateway.md`](llm-gateway.md)) |
| Agent tasks fail with `CERTIFICATE_VERIFY_FAILED: certificate has expired` | the **gateway** is serving an expired SVID — the client certs are fine, the server's is not | should not recur since S15; check `gateway.svid_loaded` (`expires_in_seconds`) and `gateway.svid_restart` in `kubectl -n agent-platform logs deploy/gateway`, then restart the gateway |
| Tasks fail with `workload identity rejected` | the caller presented no JWT-SVID, or one audienced elsewhere | that is the hop check working (S7): confirm `WORKLOAD_AUDIENCE` on the callee, that the caller is on port 8443, and that the SPIFFE port skips the mesh proxy (ADR-0012) |
| A hop worked before the mesh was involved and stops after a Linkerd change | Linkerd terminated port 8443, hiding the peer's SVID | the SPIFFE port must be in `skip-inbound-ports` and `skip-outbound-ports` on our pods |
| A run says "the model could not be reached" | the model call itself failed — gateway, SVID or timeout — not the model's answer | check `llm.fallback` and its `cause` on the agent's audit stream; since S13 the message names which fault it was |

## 8. Teardown

```bash
./scripts/teardown.sh     # deletes the kind cluster; everything is disposable
```

## 9. Phase 2 gate checklist

Passed 2026-09-12:

- [x] **Threat model addressed** — every T1–T10 has a control or a documented, scoped exception. T9 (multi-tenant isolation) is implemented: the tenant is an identity attribute, policy denies an unscoped caller, and every data accessor and approval is tenant-scoped ([`tenancy.md`](tenancy.md)).
- [x] **Traces live** — Jaeger shows end-to-end traces across agent, api, gateway and tools, with identity attributes on the `policy.decision` span.
- [x] **Dashboards live** — Prometheus scrapes all targets (`api`, `opa`, `otel-collector` all `up`); the Grafana dashboard is provisioned.
- [x] **Secret audit clean** — `./scripts/scan-secrets.sh` reports no leaks (tree + history); `./scripts/test-hooks.sh` proves the hook blocks a staged secret.
- [x] **Attacks blocked** — `./scripts/attack-tests.sh` shows all six blocked.
- [x] **Supply chain** — images/bundle signed keyless in CI; Kyverno admission policy enforces signatures (not exercised by the local kind load).
