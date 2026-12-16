"""LLM gateway: the only component that talks to a model provider.

The agent calls this over **SPIFFE mTLS** (its X.509-SVID as the client cert,
verified against the SPIRE trust bundle), and additionally presents a
**JWT-SVID** in `Authorization` so the gateway knows *which* workload is calling
— that identity keys the per-agent rate and cost limits. The gateway holds the
provider key, so the agent needs no LLM credential at all.

It exposes an OpenAI-compatible `/v1/chat/completions` and translates to the
configured provider (local Ollama by default; any OpenAI-compatible endpoint
when a key is present).
"""
from __future__ import annotations

import os
import re
import time
from urllib.parse import urlparse

import httpx
import jwt
from fastapi import FastAPI, Header, HTTPException
from jwt import PyJWKClient
from pydantic import BaseModel

from agentnhi import audit
from app.common.telemetry import instrument_fastapi, setup_telemetry, span
from app.gateway import metrics as gw_metrics
from app.gateway.limits import _parse_routes, estimate_tokens, limiter_from_env
from app.gateway.redaction import redact_messages

app = FastAPI(title="LLM gateway")
setup_telemetry("gateway")
instrument_fastapi(app)

OLLAMA_URL = os.environ.get("OLLAMA_URL", "http://host.docker.internal:11434").rstrip("/")
OLLAMA_MODEL = os.environ.get("OLLAMA_MODEL", "llama3.2:3b")

# The caller's JWT-SVID is verified against SPIRE's JWKS; its `sub` is the
# caller's SPIFFE ID and the key for the limits below.
SPIRE_JWKS_URL = os.environ.get(
    "SPIRE_JWKS_URL",
    "http://spire-oidc-discovery.agent-platform.svc.cluster.local:11080/keys",
)
GATEWAY_AUDIENCE = os.environ.get(
    "LLM_GATEWAY_AUDIENCE", "spiffe://acme.com/ns/agent-platform/sa/gateway"
)
LIMITER = limiter_from_env()
_jwks: PyJWKClient | None = None


def caller_id(authorization: str | None) -> str:
    """Verify the caller's JWT-SVID and return its SPIFFE ID."""
    token = (authorization or "").removeprefix("Bearer ").strip()
    if not token:
        raise HTTPException(status_code=401, detail="missing workload token")
    global _jwks
    if _jwks is None:
        _jwks = PyJWKClient(SPIRE_JWKS_URL)
    try:
        key = _jwks.get_signing_key_from_jwt(token).key
        claims = jwt.decode(token, key, algorithms=["ES384"], audience=GATEWAY_AUDIENCE)
    except jwt.PyJWTError as exc:
        raise HTTPException(status_code=403, detail=f"invalid workload token: {exc}")
    subject = claims.get("sub")
    if not subject:
        raise HTTPException(status_code=403, detail="workload token has no subject")
    # A revoked workload is refused here too — the gateway is a hop we own (S23).
    from app.common import revocation

    if revocation.is_revoked(subject):
        audit("llm.revoked_refused", caller=subject)
        raise HTTPException(status_code=403, detail=f"{subject} has been revoked")
    return subject


class ChatRequest(BaseModel):
    model: str | None = None
    messages: list[dict]
    response_format: dict | None = None


def _wants_json(req: ChatRequest) -> bool:
    return (req.response_format or {}).get("type") == "json_object"


def _strip_response_format() -> bool:
    """Whether to drop `response_format` before forwarding to a hosted provider.

    A strict provider may reject a field it does not support; the agent also asks
    for JSON in words, so dropping it is survivable. Off by default (S17).
    """
    return os.environ.get("LLM_STRIP_RESPONSE_FORMAT", "").strip().lower() in (
        "1", "true", "yes", "on",
    )


@app.get("/healthz")
def healthz() -> dict:
    return {"ok": True, "provider": os.environ.get("LLM_PROVIDER", "ollama")}


_SCOPE_RE = re.compile(r"^[A-Za-z0-9_.:-]{1,128}$")


def _scope(value: str | None) -> str | None:
    """Sanitise optional X-Tenant / X-Tool metadata (S41)."""
    raw = (value or "").strip()
    return raw if raw and _SCOPE_RE.match(raw) else None


def _routed_model(default: str, tenant: str | None, tool: str | None) -> str:
    """Pick the model for this request from LLM_ROUTES (tool first, then tenant)."""
    routes = _parse_routes(os.environ.get("LLM_ROUTES", ""))
    if tool and f"tool:{tool}" in routes:
        return routes[f"tool:{tool}"]
    if tenant and f"tenant:{tenant}" in routes:
        return routes[f"tenant:{tenant}"]
    return default


def _model_route() -> str:
    """Is the configured model local to this cluster, or a cloud provider?

    "Local" means data does not leave the cluster: local Ollama, or an
    in-cluster OpenAI-compatible endpoint (provider-stub / any .svc host). Any
    other OpenAI-compatible endpoint is "cloud". Policy decides whether a run
    may use the route (S27); the gateway only reports what it is configured to.
    """
    provider = os.environ.get("LLM_PROVIDER", "ollama")
    if provider == "ollama":
        return "local"
    host = (urlparse(os.environ.get("LLM_BASE_URL", "")).hostname or "").lower()
    if host == "provider-stub" or host.endswith(".svc") or host.endswith(".svc.cluster.local"):
        return "local"
    return "cloud"


@app.get("/v1/route")
def route(authorization: str | None = Header(default=None)) -> dict:
    """The model route this gateway is configured to use, for S27 policy.

    The agent asks policy before the model call and needs to know whether the
    gateway points at a local model or a cloud provider. Authenticated the same
    way as the model call: mTLS + a JWT-SVID naming the caller.
    """
    caller_id(authorization)
    provider = os.environ.get("LLM_PROVIDER", "ollama")
    model = OLLAMA_MODEL if provider == "ollama" else os.environ.get("LLM_MODEL", "")
    return {"provider": provider, "model": model, "route": _model_route()}


@app.post("/v1/chat/completions")
def chat(
    req: ChatRequest,
    authorization: str | None = Header(default=None),
    x_tenant: str | None = Header(default=None, alias="X-Tenant"),
    x_tool: str | None = Header(default=None, alias="X-Tool"),
) -> dict:
    caller = caller_id(authorization)
    provider = os.environ.get("LLM_PROVIDER", "ollama")
    # Optional attribution from the agent (S41): tenant and the tool path this
    # model call belongs to. The caller is already proved as the agent's SVID;
    # metadata only selects a budget/routing rule, never an authorization.
    tenant = _scope(x_tenant)
    tool = _scope(x_tool)

    # Rate and cost limits, keyed on the proven caller identity, and optionally
    # on the tenant/tool budgets.
    decision = LIMITER.check(caller, tenant=tenant, tool=tool)
    if not decision.allowed:
        gw_metrics.REQUESTS.labels(provider=provider, result="limited").inc()
        audit("llm.limited", caller=caller, reason=decision.reason)
        raise HTTPException(
            status_code=429,
            detail=decision.reason,
            headers={"Retry-After": str(decision.retry_after)},
        )
    # Audit metadata only — never the prompt or its contents.
    # The model that will actually run, resolved *before* the audit. The caller
    # usually names none (the agent asks for an answer, not a vendor), so auditing
    # `req.model` recorded an empty string — and "which model decided this?" is the
    # reason the field exists.
    model = req.model or (OLLAMA_MODEL if provider == "ollama" else os.environ.get("LLM_MODEL", ""))
    if provider != "ollama" and not model:
        # A hosted provider needs a model named. Fail loudly rather than forward an
        # empty `model` and let the provider return an opaque error (S17).
        gw_metrics.REQUESTS.labels(provider=provider, result="error").inc()
        raise HTTPException(status_code=500, detail="no model configured: set LLM_MODEL")
    routed = _routed_model(model, tenant, tool)
    if routed != model:
        audit("llm.routed", caller=caller, tenant=tenant or "", tool=tool or "", model_from=model, model_to=routed)
        model = routed
    audit(
        "llm.call",
        provider=provider,
        model=model,
        messages=len(req.messages),
        caller=caller,
        tenant=tenant or "",
        tool=tool or "",
    )

    if provider == "ollama":
        prompt = "\n".join(str(m.get("content", "")) for m in req.messages)
        payload: dict = {
            "model": model,
            "prompt": prompt,
            "stream": False,
            # Ask a *thinking* model not to deliberate. With `format: json` a thinking
            # model (Qwen3 and friends) puts its JSON in `thinking` and returns `response`
            # empty, so the caller receives nothing at all. Found by swapping one in — see
            # the fallback below.
            "think": False,
        }
        if _wants_json(req):
            payload["format"] = "json"
        started = time.perf_counter()
        try:
            with span("llm.provider_call", provider="ollama", model=payload["model"]):
                resp = httpx.post(f"{OLLAMA_URL}/api/generate", json=payload, timeout=180)
            resp.raise_for_status()
        except Exception:
            gw_metrics.REQUESTS.labels(provider=provider, result="error").inc()
            raise
        gw_metrics.LATENCY.labels(provider=provider).observe(time.perf_counter() - started)
        body = resp.json()
        # `response` is the answer. `thinking` is reasoning, and when a model ignores
        # the request above the answer still lands there, so take it rather than
        # handing the caller an empty string.
        content = body.get("response") or body.get("thinking", "")
        tokens = estimate_tokens(prompt) + estimate_tokens(content)
        LIMITER.charge(caller, tokens, tenant=tenant, tool=tool)
        gw_metrics.TOKENS.labels(provider=provider).inc(tokens)
        gw_metrics.REQUESTS.labels(provider=provider, result="ok").inc()
        return {"choices": [{"message": {"role": "assistant", "content": content}}]}

    # Hosted, OpenAI-compatible provider. The key lives ONLY here.
    base = os.environ.get("LLM_BASE_URL", "https://api.openai.com/v1").rstrip("/")
    # The caller usually names no model (the agent asks for an answer, not a
    # vendor), so forward the model resolved above rather than the caller's empty
    # `model` — otherwise a hosted provider receives none and fails (S17).
    payload = req.model_dump(exclude_none=True)
    payload["model"] = model
    if _strip_response_format():
        payload.pop("response_format", None)
    # Redaction before egress (T8): the only path off the cluster is a cloud
    # provider, and a prompt may carry a PII observation or a task's own personal
    # data. Local routes (Ollama, the in-cluster stub) are deliberately not
    # redacted — there the model is meant to see the data, on this machine.
    if _model_route() == "cloud":
        payload["messages"], redacted = redact_messages(payload.get("messages") or [])
        if redacted:
            gw_metrics.REDACTED.inc(redacted)
            audit("llm.redacted", caller=caller, messages=redacted)
    # The key is optional: a keyless provider (the in-cluster stub, a local
    # vLLM/LiteLLM) needs no Authorization. Sending `Bearer ` with an empty key is
    # not just useless — httpx rejects the illegal header value, so the call never
    # leaves the gateway (S17).
    headers: dict[str, str] = {}
    api_key = os.environ.get("LLM_API_KEY", "")
    if api_key:
        headers["Authorization"] = f"Bearer {api_key}"
    started = time.perf_counter()
    try:
        resp = httpx.post(
            f"{base}/chat/completions",
            headers=headers,
            json=payload,
            timeout=60,
        )
        resp.raise_for_status()
    except Exception:
        gw_metrics.REQUESTS.labels(provider=provider, result="error").inc()
        raise
    gw_metrics.LATENCY.labels(provider=provider).observe(time.perf_counter() - started)
    body = resp.json()
    # Providers report usage; fall back to an estimate if they do not.
    usage = (body.get("usage") or {}).get("total_tokens")
    if usage is None:
        usage = sum(estimate_tokens(str(m.get("content", ""))) for m in req.messages)
    tokens = int(usage)
    LIMITER.charge(caller, tokens, tenant=tenant, tool=tool)
    gw_metrics.TOKENS.labels(provider=provider).inc(tokens)
    gw_metrics.REQUESTS.labels(provider=provider, result="ok").inc()
    return body
