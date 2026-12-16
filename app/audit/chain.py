"""Hash-chain sealing for audit records (S39).

Each record is sealed into a per-tenant append-only chain: it carries a
`seq` (1, 2, 3, … within the tenant), the `prev_hash` of the previous record in
that tenant's chain, and `hash` = SHA-256 over

    f"{seq}\\n{prev_hash}\\n" + canonical-json(record without seq/prev_hash/hash)

where canonical JSON is sorted keys, compact separators, `default=str`. Any
edit to a stored record (or removal/reordering of a middle record) breaks the
hash or the link, which `verify_records` detects. An attacker who rewrites the
tail can only be caught by comparing the reported `head_hash` with a value kept
outside the store (the export is the natural anchor); the API reports it with
every verification.
"""
from __future__ import annotations

import hashlib
import json
from typing import Any

GENESIS_HASH = "0" * 64
SEAL_KEYS = ("seq", "prev_hash", "hash")


def _payload(record: dict) -> dict:
    return {k: v for k, v in record.items() if k not in SEAL_KEYS}


def canonical(record: dict) -> str:
    return json.dumps(_payload(record), sort_keys=True, separators=(",", ":"), default=str)


def record_hash(record: dict, seq: int, prev_hash: str) -> str:
    material = f"{seq}\n{prev_hash}\n{canonical(record)}".encode()
    return hashlib.sha256(material).hexdigest()


def seal(record: dict, seq: int, prev_hash: str) -> dict:
    """Return a sealed copy of `record`."""
    payload = _payload(record)
    return {
        **payload,
        "seq": seq,
        "prev_hash": prev_hash,
        "hash": record_hash(payload, seq, prev_hash),
    }


def verify_records(records: list[dict], *, require_genesis: bool = False) -> dict[str, Any]:
    """Verify records ordered oldest-first. Never raises."""
    if not records:
        return {"ok": True, "checked": 0, "head_seq": 0, "head_hash": GENESIS_HASH}
    prev_seq = None
    prev_hash = None
    for index, record in enumerate(records):
        if not isinstance(record, dict):
            return {"ok": False, "checked": index, "reason": "record is not an object"}
        seq = record.get("seq")
        ph = record.get("prev_hash")
        h = record.get("hash")
        if (
            not isinstance(seq, int)
            or isinstance(seq, bool)
            or not isinstance(ph, str)
            or not isinstance(h, str)
        ):
            return {"ok": False, "checked": index, "reason": "record is not sealed"}
        if h != record_hash(record, seq, ph):
            return {"ok": False, "checked": index, "broken_seq": seq, "reason": "hash mismatch"}
        if index == 0:
            if seq == 1 and ph != GENESIS_HASH:
                return {
                    "ok": False,
                    "checked": 0,
                    "broken_seq": seq,
                    "reason": "chain does not start at genesis",
                }
            if require_genesis and seq != 1:
                return {
                    "ok": False,
                    "checked": 0,
                    "broken_seq": seq,
                    "reason": "missing records before the first retained one",
                }
        else:
            if seq != prev_seq + 1:
                return {
                    "ok": False,
                    "checked": index,
                    "broken_seq": seq,
                    "reason": "sequence gap",
                }
            if ph != prev_hash:
                return {
                    "ok": False,
                    "checked": index,
                    "broken_seq": seq,
                    "reason": "broken chain link",
                }
        prev_seq, prev_hash = seq, h
    return {
        "ok": True,
        "checked": len(records),
        "head_seq": prev_seq,
        "head_hash": prev_hash,
    }
