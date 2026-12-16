"""Hash-chain sealing and verification (S39)."""
from __future__ import annotations

from app.audit.chain import GENESIS_HASH, seal, verify_records


def _chain(n: int = 3) -> list[dict]:
    records = []
    prev = GENESIS_HASH
    for i in range(1, n + 1):
        records.append(seal({"ts": float(i), "event": "tool.allowed", "tenant": "acme"}, i, prev))
        prev = records[-1]["hash"]
    return records


def test_a_sealed_chain_verifies():
    records = _chain()
    result = verify_records(records, require_genesis=True)
    assert result == {
        "ok": True,
        "checked": 3,
        "head_seq": 3,
        "head_hash": records[-1]["hash"],
    }


def test_a_changed_field_is_detected():
    records = _chain()
    records[1]["event"] = "tool.denied"
    result = verify_records(records)
    assert result["ok"] is False
    assert result["broken_seq"] == 2
    assert result["reason"] == "hash mismatch"


def test_a_changed_link_is_detected():
    records = _chain()
    records[2]["prev_hash"] = "f" * 64
    result = verify_records(records)
    assert result["ok"] is False
    assert result["reason"] == "hash mismatch"


def test_re_sealing_a_middle_record_breaks_the_next_link():
    records = _chain()
    records[1] = seal(
        {"ts": 2.0, "event": "tool.denied", "tenant": "acme"}, 2, records[0]["hash"]
    )
    result = verify_records(records)
    assert result["ok"] is False
    assert result["reason"] == "broken chain link"


def test_a_removed_middle_record_is_a_gap():
    records = _chain()
    result = verify_records([records[0], records[2]])
    assert result["ok"] is False
    assert result["reason"] == "sequence gap"


def test_a_missing_prefix_is_detected_when_genesis_is_required():
    records = _chain()[1:]
    assert verify_records(records, require_genesis=True)["ok"] is False
    # The bounded in-memory store may legitimately have evicted the prefix.
    assert verify_records(records, require_genesis=False)["ok"] is True


def test_an_empty_chain_is_ok():
    assert verify_records([])["ok"] is True
