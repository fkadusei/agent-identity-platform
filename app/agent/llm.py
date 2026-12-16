"""Provider-agnostic LLM tool selection.

The model only ever *proposes* a tool and its arguments. It never decides
whether the call is permitted — that is policy's job, enforced at the tool
server.

By default the call goes through the **LLM gateway** over SPIFFE mTLS, so the
agent holds no model credential. Set `LLM_GATEWAY_URL` to enable that path; the
direct-provider fallback exists only for development without a gateway.
"""
from __future__ import annotations

import json
import os
import re
import time

import httpx

from agentnhi import audit

from app.agent.guardrails import check_decision, resolve_identifiers


class AgentRevoked(Exception):
    """The gateway refused this agent's workload identity because it is revoked.

    Kept apart from a transport fault: a revoked agent is a *decision*, not an
    outage, and reporting it as "the model could not be reached" (S13) hides the
    real cause (S29).
    """


def _tool_manifest(tools: dict) -> str:
    lines = []
    for tool in tools.values():
        required = tool.input_schema.get("required") or []
        params = ", ".join(required)
        lines.append(f"- {tool.name}({params}): {tool.description}")
    return "\n".join(lines)


# A tool result can be large, and the prompt is rebuilt on every step, so each
# one is shown truncated. What the model needs is enough to decide the next move,
# not a full record — the run keeps the whole thing in its own state.
_MAX_OBSERVATION_CHARS = 600


def _observations_text(observations: list[dict]) -> str:
    lines = []
    for i, obs in enumerate(observations, start=1):
        result = json.dumps(obs.get("result", {}), sort_keys=True)
        if len(result) > _MAX_OBSERVATION_CHARS:
            result = result[:_MAX_OBSERVATION_CHARS] + "…"
        args = json.dumps(obs.get("args", {}), sort_keys=True)
        lines.append(f"{i}. {obs.get('tool')}({args}) -> {result}")
    return "\n".join(lines)


def _prompt(
    task: str, tools: dict, unavailable: dict | None = None, observations: list[dict] | None = None
) -> str:
    parts = [
        "You are a customer-support agent. Choose exactly one tool from the "
        "available list to handle the task.\n",
        f"Available tools:\n{_tool_manifest(tools)}\n\n",
    ]
    if unavailable:
        # Naming the forbidden tools matters: if we simply hide them, a small
        # model substitutes a different (allowed) tool and the run *looks* like it
        # succeeded — which is exactly the confusion this avoids.
        parts.append(
            "NOT permitted for this user's role (never choose these):\n"
            f"{_tool_manifest(unavailable)}\n\n"
        )
    if observations:
        # A second pass: the model is shown what its own calls returned, which is
        # the whole point of allowing more than one step.
        parts.append(
            "You have already done this for the task, in order:\n"
            f"{_observations_text(observations)}\n\n"
        )
    parts.append(f'Task: "{task}"\n\n')
    parts.append(
        "If the task needs a tool that is not permitted, or none of the available "
        'tools fits, reply with {"tool": null, "reason": "<why>"}.\n'
        "If a required argument is not in the task, still name the tool and leave "
        "that argument out — never invent one; the user will be asked for it.\n"
        "Otherwise reply with ONLY JSON of the form "
        '{"tool": "<name>", "args": {<arguments>}, "reason": "<short reason>", '
        '"more": true if you will need another call after this one}.'
    )
    return "".join(parts)


# What an identifier looks like in this platform: a short prefix, a dash, digits
# (o-1001, c-100, t-5001). The same shape `_extract_args` reads out of a task, so
# "the task named one" and "this looks like one" cannot drift apart.
_ID_TOKEN = re.compile(r"\b([oct]-\d+)\b")


def _extract_args(task: str) -> dict:
    """Best-effort arguments pulled from the task text.

    Small models are unreliable at filling tool arguments, and a missing
    argument would make policy fall through to deny. These are used only to
    fill gaps the model left, so the run reflects policy rather than the
    model's formatting.
    """
    args: dict = {}
    ref = _ID_TOKEN.search(task)
    if ref:
        value = ref.group(1)
        args[{"o": "order_id", "c": "customer_id", "t": "ticket_id"}[value[0]]] = value
    amount = re.search(r"(?<![\w-])(\d+(?:\.\d+)?)(?![\w-])", task)
    if amount:
        args["amount"] = float(amount.group(1))
    return args


def _fill_gaps(tool, args: dict, task: str) -> dict:
    properties = tool.input_schema.get("properties") or {}
    extracted = _extract_args(task)
    for key, value in extracted.items():
        if key in properties and args.get(key) in (None, "", 0):
            args[key] = value
    # Coerce to declared types (models often emit numbers as strings).
    from app.common.schema import coerce_args

    return coerce_args(properties, args)


def _seen_identifiers(task: str, observations: list[dict] | None) -> set[str]:
    """The identifiers the model has been shown — in the task, or in a tool result.

    A set of *tokens that look like identifiers*, not the raw text: the model answering
    `"order_id": "order"` has used a word from the task, and "order" is not an
    identifier however often it appears.
    """
    seen = set(_ID_TOKEN.findall(task))
    for obs in observations or []:
        seen |= set(_ID_TOKEN.findall(json.dumps(obs, sort_keys=True)))
    return seen


def _mtls_client() -> httpx.Client:
    """An httpx client presenting this workload's X.509-SVID, over the gateway.

    Hostname verification is off because the gateway's identity is a SPIFFE URI
    SAN, not a DNS name; the chain is still verified against the SPIRE bundle.
    """
    from agentnhi.identity import mtls_client_context

    socket = os.environ.get("SPIFFE_SOCKET", "unix:///run/spire/sockets/agent.sock")
    bundle = os.environ.get("SPIFFE_BUNDLE", "/run/spire/bundle/bundle.crt")
    ctx = mtls_client_context(socket, ca_cert_path=bundle, verify_hostname=False)
    return httpx.Client(verify=ctx, timeout=180)


_jwt_svid: tuple[float, str] = (0.0, "")


def _workload_token() -> str:
    """This workload's JWT-SVID, cached briefly.

    mTLS proves *a* workload is calling; the JWT-SVID names *which* one, so the
    gateway can key its per-agent limits on it.
    """
    global _jwt_svid
    issued, token = _jwt_svid
    if token and time.time() - issued < 300:
        return token
    from agentnhi.identity import fetch_jwt_svid

    socket = os.environ.get("SPIFFE_SOCKET", "unix:///run/spire/sockets/agent.sock")
    audience = os.environ.get(
        "LLM_GATEWAY_AUDIENCE", "spiffe://acme.com/ns/agent-platform/sa/gateway"
    )
    token = fetch_jwt_svid(socket, audience)
    _jwt_svid = (time.time(), token)
    return token


def gateway_route() -> str | None:
    """Ask the gateway which model route it is configured to use: local or cloud.

    No gateway configured (the development direct-provider path) has no in-cluster
    guarantee, so it is classified "cloud" — the conservative answer. With a
    gateway configured but unreachable, None is returned and the caller reports it
    rather than guessing.
    """
    gateway = os.environ.get("LLM_GATEWAY_URL")
    if not gateway:
        return "cloud"
    client = _mtls_client()
    try:
        resp = client.get(
            f"{gateway.rstrip('/')}/v1/route",
            headers={"Authorization": f"Bearer {_workload_token()}"},
            timeout=10,
        )
        resp.raise_for_status()
        route = (resp.json() or {}).get("route")
        return route if route in ("local", "cloud") else None
    except Exception:  # noqa: BLE001 - the caller refuses / reports the fault
        return None
    finally:
        client.close()


def _chat(prompt: str, *, tenant: str | None = None, tool: str | None = None) -> str:
    """Return the model's reply, via the gateway when configured.

    Sends the tenant and the tool path as `X-Tenant` / `X-Tool` metadata for the
    gateway's per-tenant/tool budgets and model routing (S41). It is metadata the
    gateway trusts because the caller is the proved agent SVID, like S27's
    policy context; it never widens authorization.
    """
    gateway = os.environ.get("LLM_GATEWAY_URL")
    if gateway:
        client = _mtls_client()
        headers = {"Authorization": f"Bearer {_workload_token()}"}
        if tenant:
            headers["X-Tenant"] = tenant
        if tool:
            headers["X-Tool"] = tool
        try:
            resp = client.post(
                f"{gateway.rstrip('/')}/v1/chat/completions",
                json={
                    "messages": [{"role": "user", "content": prompt}],
                    "response_format": {"type": "json_object"},
                },
                headers=headers,
            )
            # A revoked agent is refused here; name it rather than let the 403
            # surface as "the model could not be reached" (S29).
            if resp.status_code == 403 and "revoked" in resp.text.lower():
                raise AgentRevoked(resp.text.strip()[:200])
            resp.raise_for_status()
            return resp.json()["choices"][0]["message"]["content"]
        finally:
            client.close()

    # Direct provider — development without a gateway. No credential is held
    # here unless a hosted provider is configured (the gateway exists to avoid
    # that; see docs/decisions/ADR-0009).
    provider = os.environ.get("LLM_PROVIDER", "ollama")
    if provider == "ollama":
        url = os.environ.get("OLLAMA_URL", "http://host.docker.internal:11434")
        model = os.environ.get("OLLAMA_MODEL", "llama3.2:3b")
        resp = httpx.post(
            f"{url}/api/generate",
            json={"model": model, "prompt": prompt, "stream": False, "format": "json"},
            timeout=180,
        )
        return resp.json()["response"]

    base = os.environ.get("LLM_BASE_URL", "https://api.openai.com/v1").rstrip("/")
    resp = httpx.post(
        f"{base}/chat/completions",
        headers={"Authorization": f"Bearer {os.environ.get('LLM_API_KEY', '')}"},
        json={
            "model": os.environ.get("LLM_MODEL") or os.environ.get("OLLAMA_MODEL", "llama3.2:3b"),
            "messages": [{"role": "user", "content": prompt}],
            "response_format": {"type": "json_object"},
        },
        timeout=60,
    )
    return resp.json()["choices"][0]["message"]["content"]


def _no_tool(fallback: dict | None, reason: str, cause: str) -> dict:
    """A no-tool decision whose reason names the real fault.

    `cause` is machine-readable so the three ways a run ends without a tool stay
    distinguishable; `fallback` is the caller's escape hatch and wins when set.
    """
    if fallback:
        return fallback
    return {"tool": None, "args": {}, "reason": reason, "cause": cause}


def decide_tool(
    task: str,
    tools: dict,
    unavailable: dict | None = None,
    fallback: dict | None = None,
    observations: list[dict] | None = None,
    tenant: str | None = None,
    tool: str | None = None,
) -> dict:
    """Return {"tool", "args", "reason"} — and "more" when another step is needed.

    If the model cannot produce a usable decision we return **no tool** — never a
    different one. Silently substituting another action is worse than failing: a
    "refund $1000" that quietly becomes a customer lookup looks like success.

    The ways that happens are kept apart on purpose. "The model did not choose a
    usable tool" used to cover all of them, and during the 2026-09-16 incident
    that message pointed at the model for hours while the real faults were an
    expired SVID and an unreachable gateway — the model was never reached.
    """
    # 1. Did we reach the model at all? An expired certificate, an unreachable
    #    gateway and a timeout land here. This is an infrastructure fault, and
    #    nothing below it has been observed — least of all the model's answer.
    try:
        # Only pass attribution kwargs when present, so existing callers/tests
        # that stub `_chat(prompt)` keep working.
        attribution: dict = {}
        if tenant:
            attribution["tenant"] = tenant
        if tool:
            attribution["tool"] = tool
        content = _chat(_prompt(task, tools, unavailable, observations), **attribution)
    except AgentRevoked as exc:
        # A decision, not an outage: this agent's identity was revoked (S29).
        audit("llm.fallback", cause="revoked", reason=str(exc)[:200])
        return _no_tool(
            fallback, "this agent has been revoked — nothing was executed", "revoked"
        )
    except Exception as exc:  # noqa: BLE001 - never block the run on the model
        audit("llm.fallback", cause="unreachable", reason=str(exc)[:200])
        return _no_tool(
            fallback, "the model could not be reached — nothing was executed", "unreachable"
        )

    # 2. We reached it, but the reply was not JSON.
    try:
        decision = json.loads(content)
    except (ValueError, TypeError) as exc:
        audit("llm.fallback", cause="unparseable", reason=str(exc)[:200])
        return _no_tool(
            fallback,
            "the model's reply could not be understood — nothing was executed",
            "unparseable",
        )

    # 3. It parsed; now it has to name a usable tool. Anything malformed from
    #    here is about the model's answer, so the blame belongs on the model.
    try:
        chosen = decision.get("tool")
        if chosen and chosen in (unavailable or {}):
            # Deterministic: the model asked for a tool this role may not use.
            # Refuse here rather than let it pick something else instead.
            return {
                "tool": None,
                "args": {},
                "reason": f"your role may not call {chosen}",
                "refused": True,
                # The one case where we know what was asked for: the model named a
                # tool that exists but is not offered to this role.
                "refused_tool": chosen,
            }
        if not chosen:
            # The model declined. Its own "reason" is unreliable — a small model
            # tends to echo a tool *description* ("High-risk: policy may require
            # approval"), which tells the user nothing. Say something useful.
            return {
                "tool": None,
                "args": {},
                "reason": "no tool your role may call fits this task — nothing was executed",
                "refused": True,
            }
        if chosen in tools:
            tool = tools[decision["tool"]]
            args = _fill_gaps(tool, dict(decision.get("args") or {}), task)
            # An identifier the model has not been shown is a guess, not a
            # proposal (S20): the person may have named it, and if they did their
            # words win; if they did not, the argument goes back to being missing
            # and the run asks rather than acting on the wrong record.
            args, invented = resolve_identifiers(
                tool, args, _seen_identifiers(task, observations), _extract_args(task)
            )
            if invented:
                audit("llm.identifier_invented", tool=tool.name, args=",".join(invented))
            missing = check_decision(tool, args)
            if missing:
                # A required argument the task does not contain. This is the one
                # gap worth asking about rather than refusing (S18): the value is
                # in a person's head, and the person is right there. The tool is
                # kept, so the question is about *this* call and the human's
                # answer is checked by the same policy as anything else — an
                # answer is not an approval.
                return {
                    "tool": tool.name,
                    "args": args,
                    "missing": missing,
                    "clarify": True,
                    "reason": f"{tool.name} needs {', '.join(missing)}",
                }
            result = {"tool": tool.name, "args": args, "reason": decision.get("reason", "")}
            if decision.get("more"):
                # The model says it will need a look at this result before it can
                # finish (S19). Only ever an *extra* step, bounded by the graph —
                # and a tool wins over this flag, so it can never stop a call.
                result["more"] = True
            return result
        audit("llm.invalid_tool", tool=str(decision.get("tool"))[:80])
    except Exception as exc:  # noqa: BLE001 - never block the run on the model
        audit("llm.fallback", cause="unusable", reason=str(exc)[:200])

    return _no_tool(
        fallback,
        "the model did not choose a usable tool — nothing was executed",
        "unusable",
    )
