#!/bin/bash
# =============================================================================
# restore-check.sh — prove the backups restore and match the source (S44).
#
# Takes a backup directory (or takes a fresh backup if none is given), restores
# each dump into a temporary database on the same Postgres server, and compares
# every user table's row count and content digest against the live database. A
# temp database is always dropped afterwards.
#
# This verifies the logical backup/restore path and the data round trip; it is
# not a test of losing the Postgres host (use a managed/offsite backup for DR).
#
# Usage: ./scripts/restore-check.sh [backup-dir]
# =============================================================================
set -euo pipefail
. "$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)/lib.sh"
cd "$(dirname "$0")/.."

NS=agent-platform
DATABASES=(agent_platform spire keycloak)
TEMP_DBS=()
TMP_BACKUP=""

cleanup() {
  for temp in "${TEMP_DBS[@]:-}"; do
    [ -n "$temp" ] || continue
    kubectl -n "$NS" exec -c postgres deploy/postgres -- \
      psql -U agent -d postgres -q -c "DROP DATABASE IF EXISTS \"$temp\" WITH (FORCE)" >/dev/null 2>&1 || true
  done
  [ -n "$TMP_BACKUP" ] && rm -rf "$TMP_BACKUP"
}
trap cleanup EXIT

BACKUP_DIR="${1:-}"
if [ -z "$BACKUP_DIR" ]; then
  TMP_BACKUP=$(mktemp -d)
  ./scripts/backup.sh "$TMP_BACKUP" >/dev/null
  BACKUP_DIR="$TMP_BACKUP"
fi
[ -d "$BACKUP_DIR" ] || { echo "no backup directory: $BACKUP_DIR" >&2; exit 1; }

# Verify file digests against the manifest when one is present.
if [ -f "$BACKUP_DIR/manifest.json" ]; then
  python3 - "$BACKUP_DIR" <<'PY'
import hashlib, json, os, sys
backup = sys.argv[1]
with open(os.path.join(backup, "manifest.json"), encoding="utf-8") as fh:
    manifest = json.load(fh)
for db, meta in manifest.get("databases", {}).items():
    path = os.path.join(backup, meta["file"])
    if not os.path.isfile(path):
        raise SystemExit(f"missing dump: {path}")
    with open(path, "rb") as fh:
        digest = hashlib.sha256(fh.read()).hexdigest()
    if digest != meta["sha256"]:
        raise SystemExit(f"dump checksum mismatch for {db}: {digest} != {meta['sha256']}")
PY
  echo "  manifest: all dump checksums match"
fi

psql_db() { # psql_db <database> <psql args...>
  local db="$1"; shift
  kubectl -n "$NS" exec -c postgres deploy/postgres -- psql -U agent -d "$db" "$@"
}

db_digest() { # db_digest <database> -> lines of "schema.table|rows|md5"
  local db="$1" tables sql="" clause
  tables=$(psql_db "$db" -At -c \
    "SELECT schemaname||'.'||tablename FROM pg_tables WHERE schemaname NOT IN ('pg_catalog','information_schema') ORDER BY 1")
  while IFS= read -r t; do
    [ -n "$t" ] || continue
    local schema="${t%%.*}" table="${t#*.}"
    clause="SELECT '$t'::text AS tbl, count(*)::bigint AS rows, md5(coalesce(string_agg(x::text, chr(10) ORDER BY x::text), '')) AS digest FROM \"$schema\".\"$table\" x"
    if [ -z "$sql" ]; then sql="$clause"; else sql="$sql UNION ALL $clause"; fi
  done <<< "$tables"
  psql_db "$db" -At -c "SELECT * FROM ($sql) AS s ORDER BY tbl"
}

TOTAL_TABLES=0
for db in "${DATABASES[@]}"; do
  dump="$BACKUP_DIR/$db.sql"
  [ -s "$dump" ] || { echo "missing or empty dump: $dump" >&2; exit 1; }
  temp="${db}_restore_check_$$"
  TEMP_DBS+=("$temp")
  psql_db postgres -q -c "CREATE DATABASE \"$temp\"" >/dev/null
  kubectl -n "$NS" exec -i -c postgres deploy/postgres -- \
    psql -U agent -d "$temp" -q -v ON_ERROR_STOP=1 >/dev/null < "$dump"

  source_digest=$(db_digest "$db")
  restored_digest=$(db_digest "$temp")
  tables=$(printf '%s\n' "$source_digest" | grep -c . || true)
  TOTAL_TABLES=$((TOTAL_TABLES + tables))
  if [ "$source_digest" != "$restored_digest" ]; then
    echo "RESTORE MISMATCH for $db:" >&2
    diff <(printf '%s\n' "$source_digest") <(printf '%s\n' "$restored_digest") >&2 || true
    exit 1
  fi
  echo "  $db: $tables tables restored and matched"
done
echo "PASS: restored ${#DATABASES[@]} databases ($TOTAL_TABLES tables) matched the source."
