"""The platform API: login/enrollment, user administration, approvals, audit.

Endpoints:
    GET  /roles                    the role -> tool matrix (from policy)
    GET  /auth/config              is self-service signup enabled?
    POST /auth/login               username/password -> token (+roles)
    POST /auth/refresh             renew the token from the refresh token
    POST /enroll                   self-service account creation (no roles)
    GET  /admin/users              list users and their roles     (platform_admin)
    POST /admin/users              create a user                  (platform_admin)
    POST /admin/users/{id}/roles   grant a role                   (platform_admin)
    DELETE /admin/users/{id}/roles/{role}   revoke a role         (platform_admin)
    POST /admin/users/{id}/enabled enable/disable an account      (platform_admin)
    POST /admin/users/{id}/password reset a password              (platform_admin)
    DELETE /admin/users/{id}       delete a user                  (platform_admin)
    POST /tasks                    start an agent run (proxied to the agent svc)
    POST /tasks/resume             resume a paused run
    POST /approvals                create a pending approval (agent's token)
    GET  /approvals?status=pending the approval queue
    POST /approvals/{id}/decision  approve/deny                 (manager role)
    POST /approvals/verify         used by tool servers (in trust domain)
    POST /audit/events             ingest an audit record (from the services)
    GET  /audit                    your tenant's audit timeline (event/tool/user)
    GET  /audit/verify             recompute the tenant's audit hash chain
    GET  /audit/export             export the tenant audit trail (jsonl/csv)
    GET  /privacy/access           the PII access + approval trail   (manager)
    GET  /                         the web UI (when a build is present)

Callers are authenticated with a token (aud=mcp-tools). Authorization is by role
and checked **on the server** (app/api/authz.py); the UI hiding a button is
convenience, never the control.
"""
from __future__ import annotations

import csv
import io
import json
import os
import re
from pathlib import Path

import httpx
from fastapi import Depends, FastAPI, Header, HTTPException
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, Response
from fastapi.staticfiles import StaticFiles

from agentnhi import audit
from agentnhi.tokens import Delegation
from app.api.admin import router as admin_router
from app.api.auth import router as auth_router
from app.api.authz import current_delegation, require_roles, require_workload
from app.api.roles import router as roles_router
from app.api.revocations import build_revocations
from app.audit.store import build_audit_store
from app.approvals import ApprovalStore
from app.approvals.notify import notify_pending
from app.approvals.store import build_store
from app.common import hop, metrics, revocation, workload
from app.common.telemetry import instrument_fastapi, setup_telemetry

app = FastAPI(title="agent-identity-platform API")
setup_telemetry("api")
instrument_fastapi(app)
# Dev convenience: the Vite dev server (localhost:5173) is a different origin
# from the API, so without this a browser fetch fails with "Failed to fetch".
# In production the UI is served same-origin, so this never applies.
app.add_middleware(
    CORSMiddleware,
    allow_origins=["http://localhost:5173", "http://127.0.0.1:5173"],
    allow_methods=["*"],
    allow_headers=["*"],
)
app.include_router(auth_router)
app.include_router(admin_router)
app.include_router(roles_router)
# Both durable when DATABASE_URL is set (a restart no longer forgets them).
_store = build_store()
# The audit trail used to be an in-memory deque in *this* process, which meant two
# replicas each held a different subset of the events and a rollout wiped it. An
# oversight view cannot be built on that, so it uses the same durable store the
# approvals do, and falls back to memory only when there is no database.
_audit = build_audit_store()
# The revocation authority (S23): the workload identities cut off at every hop we
# own. The api is the writer and registers an in-process source, so its own
# admission check reads the store directly; every other service fetches it.
_revocations = build_revocations()
revocation.set_source(lambda: _revocations.ids())


@app.middleware("http")
async def _count_requests(request, call_next):
    """Count every request by its route template (low label cardinality)."""
    response = await call_next(request)
    route = request.scope.get("route")
    metrics.HTTP_REQUESTS.labels(
        request.method, getattr(route, "path", "unknown"), response.status_code
    ).inc()
    return response


@app.middleware("http")
async def _cache_headers(request, call_next):
    """Say how long each response may be reused, because silence is not neutral.

    With only `Last-Modified`/`ETag` and no `Cache-Control`, browsers fall back to
    *heuristic* freshness — a fraction of the time since the file changed — and will
    happily run a build several deploys old. That is not hypothetical: a fixed UI kept
    showing the bug it had been fixed for, because the browser had the shell and the
    bundle from before and never asked again.

    So: the shell is revalidated on every load (cheap — the ETag turns it into a 304),
    and the bundles are content-hashed, so they can be cached forever.
    """
    response = await call_next(request)
    path = request.url.path
    if path.startswith("/assets/"):
        response.headers["Cache-Control"] = "public, max-age=31536000, immutable"
    elif path in ("/", "/index.html"):
        response.headers["Cache-Control"] = "no-cache"
    return response


def get_store() -> ApprovalStore:
    return _store


@app.get("/metrics")
def metrics_endpoint(store: ApprovalStore = Depends(get_store)):
    """Prometheus scrape target.

    The backlog gauge is refreshed here, from the store, instead of only when an
    approval changes: with two replicas, the one that handled the change is the
    only one whose gauge moves, so every other replica reports a stale queue — and
    an autoscaler reading `max()` across them scales on the stale value (S6). A
    scrape is the one moment the number is actually read, so read it there.
    """
    try:
        metrics.APPROVALS_PENDING.set(store.pending_count())
    except Exception:  # a broken scrape is worse than a stale gauge
        pass
    return metrics.metrics_response()


@app.get("/healthz")
def healthz() -> dict:
    return {"ok": True}


# ---------------------------------------------------------------------------
# Agent tasks (proxied to the agent service)
# ---------------------------------------------------------------------------
def _agent_url() -> str:
    return os.environ.get("AGENT_URL", "http://agent:8081").rstrip("/")


def _agent_error(resp: httpx.Response) -> str:
    """The agent's own `detail`, not its raw JSON.

    The agent answers a refusal as ``{"detail": "..."}`` (FastAPI's shape).
    Forwarding ``resp.text`` nested that JSON *inside* the API's own
    ``{"detail": ...}``, so the UI rendered the whole envelope as the message:
    ``Error: {"detail":"..."}``. Pull the field out and fall back to the body.
    """
    try:
        body = resp.json()
    except ValueError:
        return resp.text[:300]
    detail = body.get("detail") if isinstance(body, dict) else None
    if isinstance(detail, str) and detail:
        return detail[:300]
    return resp.text[:300]


def _to_agent(path: str, body: dict, token: str, timeout: float) -> dict:
    """Call the agent on a hop we own (S7): our SVID, and our name in a header.

    The browser's token rides along unchanged — it is what the agent acts for —
    but the hop itself is proved, so the agent knows the api is calling.
    """
    url = f"{_agent_url()}{path}"
    client, workload_headers = hop.open_hop(url, workload.AGENT, timeout=timeout)
    try:
        resp = client.post(
            url,
            json=body,
            headers={"Authorization": f"Bearer {token}", **workload_headers},
        )
    finally:
        client.close()
    if resp.status_code != 200:
        raise HTTPException(status_code=resp.status_code, detail=_agent_error(resp))
    return resp.json()


@app.post("/tasks")
def start_task(body: dict, authorization: str | None = Header(default=None)) -> dict:
    token = (authorization or "").removeprefix("Bearer ").strip()
    return _to_agent("/run", body, token, 180)


@app.post("/tasks/resume")
def resume_task(body: dict, authorization: str | None = Header(default=None)) -> dict:
    # Forward the caller's token: if the agent restarted, the graph state is
    # durable but the token is not, so the resume needs it again.
    token = (authorization or "").removeprefix("Bearer ").strip()
    return _to_agent("/resume", body, token, 120)


# ---------------------------------------------------------------------------
# Approvals
# ---------------------------------------------------------------------------
@app.post("/approvals")
def create_approval(
    body: dict,
    delegation: Delegation = Depends(current_delegation),
    store: ApprovalStore = Depends(get_store),
    # Only the agent creates approvals, and it proves it (S7) — a bare token is
    # not enough, because creating an approval is the step that makes a
    # high-risk action possible.
    caller: str = Depends(require_workload(workload.AGENT)),
) -> dict:
    tool = body.get("tool")
    if not tool:
        raise HTTPException(status_code=400, detail="tool is required")
    approval = store.create(
        tool=tool,
        args=body.get("args", {}),
        user=delegation.user,
        agent=delegation.workload,
        reason=body.get("reason", ""),
        tenant=delegation.tenant or "",
    )
    audit(
        "approval.created",
        approval_id=approval.id,
        spiffe_id=delegation.workload,
        sub=delegation.user,
        tenant=delegation.tenant or "",
        tool=tool,
        expires_at=approval.expires_at,
    )
    # Tell whoever is on call (S38). Best-effort: a webhook failure is audited
    # but never blocks a request that policy permits to wait for approval.
    if notify_pending(approval):
        audit("approval.notified", approval_id=approval.id, tool=tool)
    elif os.environ.get("APPROVAL_WEBHOOK_URL", "").strip():
        audit("approval.notify_failed", approval_id=approval.id, tool=tool)
    return approval.as_dict()


@app.get("/approvals")
def list_approvals(
    status: str | None = None,
    delegation: Delegation = Depends(current_delegation),
    store: ApprovalStore = Depends(get_store),
) -> list[dict]:
    """The queue, scoped to the caller's tenant."""
    tenant = delegation.tenant or ""
    items = store.pending(tenant) if status == "pending" else store.all(tenant)
    return [a.as_dict() for a in items]


@app.post("/approvals/verify")
def verify_approval(
    body: dict,
    store: ApprovalStore = Depends(get_store),
    # Called by the tool server, and only by it: this is the authority that lets
    # a high-risk action through (S7).
    caller: str = Depends(require_workload(workload.TOOLS)),
) -> dict:
    """Called by the tool server. The approvals service is the authority here."""
    valid = store.verify(
        body.get("approval_id", ""),
        tool=body.get("tool", ""),
        args=body.get("args", {}),
        user=body.get("user", ""),
        agent=body.get("agent", ""),
        tenant=body.get("tenant", ""),
    )
    return {"valid": valid}


@app.post("/approvals/{approval_id}/decision")
def decide_approval(
    approval_id: str,
    body: dict,
    delegation: Delegation = Depends(require_roles("manager")),
    store: ApprovalStore = Depends(get_store),
) -> dict:
    existing = store.get(approval_id, delegation.tenant or "")
    if existing is not None and existing.status == "expired":
        raise HTTPException(status_code=409, detail="approval has expired")
    approval = store.decide(
        approval_id,
        approver=delegation.user,
        approved=bool(body.get("approved")),
        note=body.get("note"),
        tenant=delegation.tenant or "",
    )
    if approval is None:
        raise HTTPException(
            status_code=409,
            detail="approval not found, already decided, or self-approval is not allowed",
        )
    audit(
        "approval.decided",
        approval_id=approval.id,
        approver=delegation.user,
        decision=approval.status,
        tool=approval.tool,
    )
    return approval.as_dict()


# ---------------------------------------------------------------------------
# Workload revocation (S23)
# ---------------------------------------------------------------------------
@app.get("/workloads/revoked")
def list_revoked(
    # Only our own services consult this, and they name themselves (S7).
    caller: str = Depends(require_workload(workload.AGENT, workload.TOOLS, workload.GATEWAY)),
) -> dict:
    """The revoked SPIFFE IDs, for the services that enforce admission."""
    return {"revoked": sorted(_revocations.ids())}


@app.get("/admin/workloads/revoked")
def list_revoked_admin(
    delegation: Delegation = Depends(require_roles("platform_admin")),
) -> list[dict]:
    return _revocations.all()


@app.post("/admin/workloads/revoke")
def revoke_workload(
    body: dict,
    delegation: Delegation = Depends(require_roles("platform_admin")),
) -> dict:
    spiffe_id = (body.get("spiffe_id") or "").strip()
    if not spiffe_id:
        raise HTTPException(status_code=400, detail="spiffe_id is required")
    reason = body.get("reason") or ""
    record = _revocations.revoke(spiffe_id, reason=reason, by=delegation.user)
    audit("workload.revoked", spiffe_id=spiffe_id, by=delegation.user, reason=reason)
    return record


@app.post("/admin/workloads/restore")
def restore_workload(
    body: dict,
    delegation: Delegation = Depends(require_roles("platform_admin")),
) -> dict:
    spiffe_id = (body.get("spiffe_id") or "").strip()
    if not spiffe_id:
        raise HTTPException(status_code=400, detail="spiffe_id is required")
    removed = _revocations.restore(spiffe_id)
    audit("workload.restored", spiffe_id=spiffe_id, by=delegation.user)
    return {"spiffe_id": spiffe_id, "restored": removed}


# ---------------------------------------------------------------------------
# Audit timeline
# ---------------------------------------------------------------------------
@app.post("/audit/events")
def ingest_audit(
    record: dict,
    # The agent and the tool server forward their audit events here, and each
    # names itself (S7). This route took no credential at all before — the mesh
    # was the only thing standing in front of it, which meant any meshed pod
    # could forge an audit event.
    caller: str = Depends(require_workload(workload.AGENT, workload.TOOLS)),
) -> dict:
    sealed = _audit.append(record)
    metrics.AUDIT_EVENTS.labels(str(record.get("event", "unknown"))).inc()
    return {"ok": True, "seq": sealed.get("seq"), "hash": sealed.get("hash")}


@app.get("/audit")
def get_audit(
    delegation: Delegation = Depends(current_delegation),
    limit: int = 100,
    event: str | None = None,
    tool: str | None = None,
    sub: str | None = None,
) -> list[dict]:
    """The audit timeline for the caller's tenant (newest first).

    Authenticated and tenant-scoped. The trail names users, tools and decisions,
    so leaving this open told anything that could reach the API about every
    tenant's activity — including which of its users looked at personal data.
    """
    return _audit.query(
        limit=max(1, min(limit, 500)),
        event=event,
        tool=tool,
        sub=sub,
        tenant=delegation.tenant or "",
    )


@app.get("/audit/verify")
def verify_audit(
    delegation: Delegation = Depends(current_delegation),
) -> dict:
    """Recompute the caller's tenant hash chain; report tampering (S39).

    Each audit record carries `seq`, `prev_hash` and `hash`; a change to any
    record — or a removed/reordered one — breaks the chain and is named here.
    `head_hash` is the anchor to keep outside the store (the export carries the
    same values); rewriting the whole chain is only detectable against it.
    """
    return _audit.verify(delegation.tenant or "")


def _csv_value(value: object) -> str:
    if isinstance(value, (dict, list)):
        return json.dumps(value, sort_keys=True, default=str)
    return "" if value is None else str(value)


@app.get("/audit/export")
def export_audit(
    format: str = "jsonl",
    limit: int = 10_000,
    delegation: Delegation = Depends(current_delegation),
) -> Response:
    """Export the caller's tenant audit trail oldest-first, with its chain (S39).

    JSON Lines is the default: one sealed record per line, so an auditor can
    verify the chain offline. CSV carries the same fields. The export is
    tenant-scoped, like `GET /audit`.
    """
    if format not in {"jsonl", "csv"}:
        raise HTTPException(status_code=400, detail="format must be jsonl or csv")
    tenant = delegation.tenant or ""
    records = _audit.export(tenant, limit=max(1, min(limit, 10_000)))
    safe = re.sub(r"[^A-Za-z0-9_.-]", "_", tenant or "unscoped")
    if format == "jsonl":
        body = "".join(json.dumps(r, sort_keys=True, default=str) + "\n" for r in records)
        return Response(
            content=body,
            media_type="application/x-ndjson",
            headers={"Content-Disposition": f'attachment; filename="audit-{safe}.jsonl"'},
        )
    standard = ["seq", "ts", "event", "sub", "tenant", "tool", "decision", "prev_hash", "hash"]
    extra = sorted({k for r in records for k in r if k not in standard})
    fields = standard + extra
    buffer = io.StringIO()
    writer = csv.DictWriter(buffer, fieldnames=fields, extrasaction="ignore")
    writer.writeheader()
    for record in records:
        writer.writerow({k: _csv_value(record.get(k)) for k in fields})
    return Response(
        content=buffer.getvalue(),
        media_type="text/csv",
        headers={"Content-Disposition": f'attachment; filename="audit-{safe}.csv"'},
    )


# ---------------------------------------------------------------------------
# Privacy: who looked at personal data, why, and who approved it
# ---------------------------------------------------------------------------
PII_TOOL = "privacy.pii.read"
# Everything that can be said about an attempt on PII: the tool server's four
# outcomes, plus the agent refusing *before* the tool server ever sees the call
# (the agent is only offered the tools a role may call, so `alice` asking for PII
# never reaches it). Without agent.refused, "who tried and was turned away" — the
# most interesting row a privacy view has — would be missing.
_TOOL_EVENTS = {
    "tool.allowed",
    "tool.denied",
    "tool.approval_required",
    "tool.error",
    "agent.refused",
}


@app.get("/privacy/access")
def privacy_access(
    delegation: Delegation = Depends(require_roles("manager")),
    store: ApprovalStore = Depends(get_store),
) -> dict:
    """The PII access trail and the approvals behind it, scoped to your tenant.

    An oversight view rather than another queue: personal-data reads are rare and
    always deliberate, so each one is shown next to the decision that permitted
    it. Reading PII needs the `privacy` role *and* manager approval, so a request
    and its approval are two records about the same act.

    The trail is durable and shared (see app/audit/store.py), so every replica
    gives the same answer and a restart does not clear it.

    One limit remains: a request from a role with no PII access never reaches the
    tool server — the agent only offers permitted tools — so it leaves no
    `tool.denied` record. What is below is every attempt the *tool server* saw.
    """
    tenant = delegation.tenant or ""
    access = [
        {
            "event": e.get("event", ""),
            "user": e.get("sub", ""),
            "tool": e.get("tool", ""),
            "decision": e.get("decision")
            or (
                "approval_required"
                if e.get("event") == "tool.approval_required"
                else "refused"
                if e.get("event") == "agent.refused"
                else ""
            ),
            "reason": e.get("reason", ""),
            "policy_version": e.get("policy_version", ""),
            "at": e.get("ts", 0),
        }
        for e in _audit.query(tool=PII_TOOL, tenant=tenant, limit=500)
        if e.get("event") in _TOOL_EVENTS
    ]
    approvals = [a.as_dict() for a in store.all(tenant) if a.tool == PII_TOOL]
    return {"tool": PII_TOOL, "tenant": tenant, "access": access, "approvals": approvals}


# ---------------------------------------------------------------------------
# Web UI (served from the same origin when a build is present)
# ---------------------------------------------------------------------------
_WEB_DIR = Path(os.environ.get("WEB_DIR", "/workspace/app/web/dist"))
if _WEB_DIR.is_dir():
    app.mount("/assets", StaticFiles(directory=_WEB_DIR / "assets"), name="assets")

    @app.get("/")
    def index() -> FileResponse:
        return FileResponse(_WEB_DIR / "index.html")

    @app.get("/favicon.svg")
    def favicon() -> FileResponse:
        # The browser asks for this at the site root; the UI is served from here,
        # so the icon has to be too (only /assets and / are mounted otherwise).
        return FileResponse(_WEB_DIR / "favicon.svg", media_type="image/svg+xml")


def main() -> None:
    """Serve the api: SPIFFE mTLS for machine callers, plain for the browser (S7)."""
    from app.common.server import run

    run(
        "app.api.main:app",
        int(os.environ.get("SPIFFE_PORT", "8443")),
        service="api",
        edge_port=int(os.environ.get("PORT", "8080")),
    )


if __name__ == "__main__":
    main()
