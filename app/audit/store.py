"""The audit trail: one record per event, queryable, and durable.

Audit is the *evidence* layer — "which workload did what, on whose behalf, and why
was it allowed" — so it has to survive a restart and give the same answer whichever
replica you ask. An in-memory deque in the API process did neither: with two
replicas each pod held a different subset of events, and a rollout wiped it. For
an oversight view (who read personal data, and who approved it) that is a
correctness problem, not a cosmetic one.

Two backends, chosen by :func:`build_audit_store`:

* :class:`AuditStore` — in-memory and bounded (tests, a single-process demo);
* :class:`PostgresAuditStore` — durable and shared, selected when `DATABASE_URL`
  is set.

Records arrive already redacted: `agentnhi.audit` strips secrets and personal data
before a record leaves the service that emitted it, so nothing here has to decide
what is safe to store.
"""
from __future__ import annotations

import json
import threading
from collections import deque

from app.audit.chain import GENESIS_HASH, seal, verify_records
from app.common.db import connect, database_configured, database_url

_SCHEMA = """
CREATE TABLE IF NOT EXISTS audit_events (
    id       bigserial PRIMARY KEY,
    ts       double precision NOT NULL,
    event    text NOT NULL,
    "sub"    text NOT NULL DEFAULT '',
    tenant   text NOT NULL DEFAULT '',
    tool     text,
    decision text,
    record   jsonb NOT NULL,
    seq      bigint,
    prev_hash text,
    hash     text
);
CREATE INDEX IF NOT EXISTS audit_events_id_idx ON audit_events (id DESC);
CREATE INDEX IF NOT EXISTS audit_events_tool_idx ON audit_events (tool);
CREATE INDEX IF NOT EXISTS audit_events_tenant_idx ON audit_events (tenant);
-- S39: hash chain per tenant.
ALTER TABLE audit_events ADD COLUMN IF NOT EXISTS seq bigint;
ALTER TABLE audit_events ADD COLUMN IF NOT EXISTS prev_hash text;
ALTER TABLE audit_events ADD COLUMN IF NOT EXISTS hash text;
CREATE TABLE IF NOT EXISTS audit_chain (
    tenant text PRIMARY KEY,
    seq    bigint NOT NULL DEFAULT 0,
    hash   text NOT NULL DEFAULT ''
);
"""

# The in-memory ceiling. Postgres has no equivalent — durability is the point.
MAX_IN_MEMORY = 500


def _columns(record: dict) -> tuple[float, str, str, str, Any, Any]:
    """The indexed fields, pulled out of the record.

    Only these are queryable; the record itself is kept whole, because the point
    of the trail is to be able to read what happened.
    """
    return (
        float(record.get("ts") or 0.0),
        str(record.get("event") or ""),
        str(record.get("sub") or ""),
        str(record.get("tenant") or ""),
        record.get("tool"),
        record.get("decision"),
    )


def _matches(
    record: dict,
    *,
    event: str | None = None,
    tool: str | None = None,
    sub: str | None = None,
    tenant: str | None = None,
) -> bool:
    if event and record.get("event") != event:
        return False
    if tool and record.get("tool") != tool:
        return False
    if sub and record.get("sub") != sub:
        return False
    # `tenant=None` means "do not filter" — distinct from a tenant of "".
    if tenant is not None and (record.get("tenant") or "") != tenant:
        return False
    return True


class AuditStore:
    """In-memory backend (not durable, not shared between processes)."""

    def __init__(self, maxlen: int = MAX_IN_MEMORY) -> None:
        self._records: deque[dict] = deque(maxlen=maxlen)
        self._heads: dict[str, tuple[int, str]] = {}
        self._lock = threading.Lock()

    def append(self, record: dict) -> dict:
        with self._lock:
            tenant = str(record.get("tenant") or "")
            seq, prev_hash = self._heads.get(tenant, (0, GENESIS_HASH))
            sealed = seal(record, seq + 1, prev_hash)
            self._records.appendleft(sealed)
            self._heads[tenant] = (seq + 1, sealed["hash"])
            return sealed

    def _tenant_records(self, tenant: str) -> list[dict]:
        with self._lock:
            records = list(self._records)
        # Oldest first for the chain.
        return [
            r for r in reversed(records) if str(r.get("tenant") or "") == tenant
        ]

    def verify(self, tenant: str) -> dict:
        records = self._tenant_records(tenant)
        result = verify_records(records, require_genesis=False)
        result["from_seq"] = records[0]["seq"] if records else 0
        result["truncated"] = bool(records and records[0]["seq"] > 1)
        return result

    def export(self, tenant: str, limit: int = 10_000) -> list[dict]:
        records = self._tenant_records(tenant)
        return records[-limit:]

    def query(
        self,
        *,
        limit: int = 100,
        event: str | None = None,
        tool: str | None = None,
        sub: str | None = None,
        tenant: str | None = None,
    ) -> list[dict]:
        with self._lock:
            records = list(self._records)
        found = [
            r for r in records if _matches(r, event=event, tool=tool, sub=sub, tenant=tenant)
        ]
        return found[:limit]


class PostgresAuditStore:
    """Durable, shared backend. Same semantics as :class:`AuditStore`."""

    def __init__(self, url: str | None = None) -> None:
        # url=None means "use the PG* environment" (see app/common/db.py).
        self._url = url
        self.ensure_schema()
        self._backfill_legacy()

    def ensure_schema(self) -> None:
        with connect(self._url) as conn:
            conn.execute(_SCHEMA)

    def _backfill_legacy(self) -> None:
        """Seal rows created before the chain existed (S39 migration).

        Runs in one transaction and locks each tenant's chain row before
        extending it, so a concurrent append cannot interleave.
        """
        with connect(self._url) as conn:
            with conn.transaction():
                rows = conn.execute(
                    "SELECT id, record FROM audit_events WHERE hash IS NULL ORDER BY id"
                ).fetchall()
                for row_id, record in rows:
                    tenant = str(record.get("tenant") or "")
                    conn.execute(
                        "INSERT INTO audit_chain (tenant, seq, hash) VALUES (%s, 0, %s) "
                        "ON CONFLICT (tenant) DO NOTHING",
                        (tenant, GENESIS_HASH),
                    )
                    head = conn.execute(
                        "SELECT seq, hash FROM audit_chain WHERE tenant = %s FOR UPDATE",
                        (tenant,),
                    ).fetchone()
                    seq = int(head[0]) + 1
                    prev_hash = head[1] or GENESIS_HASH
                    sealed = seal(record, seq, prev_hash)
                    conn.execute(
                        "UPDATE audit_events SET record = %s::jsonb, seq = %s, prev_hash = %s, "
                        "hash = %s WHERE id = %s",
                        (json.dumps(sealed, default=str), seq, prev_hash, sealed["hash"], row_id),
                    )
                    conn.execute(
                        "UPDATE audit_chain SET seq = %s, hash = %s WHERE tenant = %s",
                        (seq, sealed["hash"], tenant),
                    )

    def _conn(self):
        """A connection with the schema ensured.

        `CREATE TABLE IF NOT EXISTS` is a cheap no-op when the table is there, so
        the store survives a database reset under it.
        """
        conn = connect(self._url)
        conn.execute(_SCHEMA)
        return conn

    def append(self, record: dict) -> dict:
        tenant = str(record.get("tenant") or "")
        with self._conn() as conn:
            with conn.transaction():
                conn.execute(
                    "INSERT INTO audit_chain (tenant, seq, hash) VALUES (%s, 0, %s) "
                    "ON CONFLICT (tenant) DO NOTHING",
                    (tenant, GENESIS_HASH),
                )
                head = conn.execute(
                    "SELECT seq, hash FROM audit_chain WHERE tenant = %s FOR UPDATE",
                    (tenant,),
                ).fetchone()
                seq = int(head[0]) + 1
                prev_hash = head[1] or GENESIS_HASH
                sealed = seal(record, seq, prev_hash)
                ts, event, sub, tenant_col, tool, decision = _columns(sealed)
                conn.execute(
                    'INSERT INTO audit_events (ts, event, "sub", tenant, tool, decision, record, '
                    "seq, prev_hash, hash) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s)",
                    (
                        ts,
                        event,
                        sub,
                        tenant_col,
                        tool,
                        decision,
                        json.dumps(sealed, default=str),
                        seq,
                        prev_hash,
                        sealed["hash"],
                    ),
                )
                conn.execute(
                    "UPDATE audit_chain SET seq = %s, hash = %s WHERE tenant = %s",
                    (seq, sealed["hash"], tenant),
                )
        return sealed

    def _tenant_records(self, tenant: str) -> list[dict]:
        with self._conn() as conn:
            rows = conn.execute(
                "SELECT record FROM audit_events WHERE tenant = %s "
                "ORDER BY seq ASC NULLS LAST, id ASC",
                (tenant,),
            ).fetchall()
        return [row[0] for row in rows]

    def verify(self, tenant: str) -> dict:
        records = self._tenant_records(tenant)
        result = verify_records(records, require_genesis=True)
        result["from_seq"] = records[0].get("seq") if records else 0
        return result

    def export(self, tenant: str, limit: int = 10_000) -> list[dict]:
        with self._conn() as conn:
            rows = conn.execute(
                "SELECT record FROM audit_events WHERE tenant = %s "
                "ORDER BY seq ASC NULLS LAST, id ASC LIMIT %s",
                (tenant, limit),
            ).fetchall()
        return [row[0] for row in rows]

    def query(
        self,
        *,
        limit: int = 100,
        event: str | None = None,
        tool: str | None = None,
        sub: str | None = None,
        tenant: str | None = None,
    ) -> list[dict]:
        # One static statement rather than SQL assembled from interpolated
        # fragments: `(%s IS NULL OR col = %s)` is the filter, and every value is
        # a bound parameter. `tenant=None` means "no filter"; "" is a real tenant
        # (an unscoped identity), which is why the check is IS NULL and not
        # truthiness.
        with self._conn() as conn:
            # The ::text casts are load-bearing: Postgres cannot infer the type
            # of a bare NULL parameter, so `%s IS NULL` alone is a type error.
            rows = conn.execute(
                "SELECT record FROM audit_events "
                "WHERE (%(event)s::text IS NULL OR event = %(event)s::text) "
                '  AND (%(tool)s::text IS NULL OR tool = %(tool)s::text) '
                '  AND (%(sub)s::text IS NULL OR "sub" = %(sub)s::text) '
                "  AND (%(tenant)s::text IS NULL OR tenant = %(tenant)s::text) "
                "ORDER BY id DESC LIMIT %(limit)s",
                {"event": event, "tool": tool, "sub": sub, "tenant": tenant, "limit": limit},
            ).fetchall()
        return [row[0] for row in rows]


def build_audit_store() -> AuditStore | PostgresAuditStore:
    """Postgres when a database is configured, else in-memory.

    The in-memory default is deliberate: `./start.sh` runs the whole platform
    without a database, and a demo should not require one to show an audit trail.
    """
    if database_configured():
        return PostgresAuditStore(database_url())
    return AuditStore()
