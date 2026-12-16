"""Prometheus counters for the LLM gateway, exposed on its health listener.

The API's `/metrics` covers the platform counters derived from the audit stream;
these are the gateway's own questions — is the model path healthy, how much are
we spending, are prompts being redacted, how slow is the provider? Kept separate
from `app/common/metrics.py` because the gateway is its own process.

Labels are bounded: `provider` (ollama | openai-compatible), `result`
(ok | limited | error). There is deliberately no caller label — a SPIFFE ID per
series is fine in the audit trail, not a dashboard; the gateway's durable
per-caller counters live in Postgres (`app/gateway/limits.py`).
"""
from __future__ import annotations

from prometheus_client import Counter, Histogram

REQUESTS = Counter(
    "agent_platform_gateway_requests_total",
    "Chat-completion requests handled by the gateway, by outcome",
    ["provider", "result"],
)

TOKENS = Counter(
    "agent_platform_gateway_tokens_total",
    "Model tokens charged (provider-reported usage or the estimate)",
    ["provider"],
)

LATENCY = Histogram(
    "agent_platform_gateway_request_seconds",
    "Provider call latency, seconds",
    ["provider"],
    # A local 3B model can take seconds; a cloud call usually <2s. Buckets cover
    # both without drowning in series.
    buckets=(0.05, 0.1, 0.25, 0.5, 1.0, 2.5, 5.0, 10.0, 30.0, 60.0, 180.0),
)

REDACTED = Counter(
    "agent_platform_gateway_redacted_messages_total",
    "Messages redacted before cloud egress (S33)",
)
