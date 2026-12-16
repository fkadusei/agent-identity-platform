"""Redact personal data and secrets from prompts before they leave for a cloud model.

The audit redactor (``agentnhi.audit``) removes secrets and PII by *field name*; a
prompt is free text (prose plus JSON observations), so this works on *values*:
JWTs, bearer tokens, JSON fields with PII names, email addresses, phone numbers and
card-like digit runs. It runs in the gateway before the hosted-provider call — the
only egress — and only when the route is cloud. The local Ollama / provider-stub
path never leaves the cluster, and there the model is meant to see the data.
"""
from __future__ import annotations

import re
from typing import Any

_JWT_RE = re.compile(r"eyJ[A-Za-z0-9_\-]{8,}\.[A-Za-z0-9_\-]{8,}\.[A-Za-z0-9_\-]{8,}")
_BEARER_RE = re.compile(r"(?i)bearer\s+[A-Za-z0-9._\-]+")
_EMAIL_RE = re.compile(r"[A-Za-z0-9._%+\-]+@[A-Za-z0-9.\-]+\.[A-Za-z]{2,}")
# 13-19 digit runs, optionally separated — card-like; deliberately conservative.
_CARD_RE = re.compile(r"(?<![\w-])(?:\d[ -]?){13,19}(?![\w-])")
# Phone shapes that do not swallow dates (2024-03-01 is not 3-3-4) or order ids.
_PHONE_RE = re.compile(
    r"(?<![\w-])(?:"
    r"\+\d[\d .\-]{6,14}\d"
    r"|\(\d{2,4}\)\s?\d{3,4}[\s.-]\d{3,4}"
    r"|\d{3}[\s.-]\d{3}[\s.-]\d{4}"
    r")(?![\w-])"
)
# A JSON field whose name says it is personal data: mask the string value.
_JSON_PII_RE = re.compile(
    r'("(?:name|full_name|first_name|last_name|customer_name|username|email|'
    r'email_address|phone|phone_number|ssn|tax_id|address|street|city|'
    r'postal_code|zip|dob|date_of_birth|card|card_number|pan|cvv|cvc|iban|'
    r'account_number|routing_number)"\s*:\s*)"(?:[^"\\]|\\.)*"',
    re.IGNORECASE,
)


def redact_text(text: str) -> str:
    """Mask secrets and common PII patterns in free text."""
    text = _JSON_PII_RE.sub(r'\1"[REDACTED:pii]"', text)
    text = _JWT_RE.sub("[REDACTED:jwt]", text)
    text = _BEARER_RE.sub("Bearer [REDACTED]", text)
    text = _EMAIL_RE.sub("[REDACTED:pii]", text)
    text = _CARD_RE.sub("[REDACTED:pii]", text)
    text = _PHONE_RE.sub("[REDACTED:pii]", text)
    return text


def redact_messages(messages: list[dict]) -> tuple[list[dict], int]:
    """Return ``(messages, changed_count)``; only string ``content`` is rewritten."""
    out: list[Any] = []
    changed = 0
    for m in messages:
        if isinstance(m, dict) and isinstance(m.get("content"), str):
            masked = redact_text(m["content"])
            if masked != m["content"]:
                changed += 1
            out.append({**m, "content": masked})
        else:
            out.append(m)
    return out, changed
