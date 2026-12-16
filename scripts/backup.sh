#!/bin/bash
# =============================================================================
# backup.sh — logical backup of the platform's Postgres databases (S44).
#
# Dumps agent_platform (approvals, audit events + hash chain, checkpoints,
# revocations, LLM counters), spire (the workload registry) and keycloak (users,
# roles and the realm) with pg_dump, and writes a manifest with the SHA-256 of
# each dump so a restore can verify the file it is reading.
#
# Usage: ./scripts/backup.sh [destination-dir]
#        default: backups/<UTC timestamp>/
# Verify the backups restore cleanly: ./scripts/restore-check.sh <dir>
# =============================================================================
set -euo pipefail
. "$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)/lib.sh"
cd "$(dirname "$0")/.."

NS=agent-platform
DATABASES=(agent_platform spire keycloak)
DEST="${1:-backups/$(date -u +%Y%m%dT%H%M%SZ)}"
mkdir -p "$DEST"

for db in "${DATABASES[@]}"; do
  file="$DEST/$db.sql"
  kubectl -n "$NS" exec -c postgres deploy/postgres -- \
    pg_dump -U agent -d "$db" --no-owner --no-privileges > "$file"
  # Never leave an empty dump looking like a backup.
  [ -s "$file" ] || { echo "backup failed: $db dump is empty" >&2; exit 1; }
  echo "  dumped $db -> $file ($(wc -c < "$file" | tr -d ' ') bytes)"
done

python3 - "$DEST" "${DATABASES[@]}" <<'PY'
import hashlib, json, os, subprocess, sys
from datetime import datetime, timezone

dest, *databases = sys.argv[1:]
rev = subprocess.run(
    ["git", "rev-parse", "--short", "HEAD"], capture_output=True, text=True
).stdout.strip()
manifest = {"created_at": datetime.now(timezone.utc).isoformat(), "git_revision": rev, "databases": {}}
for db in databases:
    path = os.path.join(dest, f"{db}.sql")
    with open(path, "rb") as fh:
        digest = hashlib.sha256(fh.read()).hexdigest()
    manifest["databases"][db] = {"file": f"{db}.sql", "sha256": digest, "bytes": os.path.getsize(path)}
with open(os.path.join(dest, "manifest.json"), "w", encoding="utf-8") as fh:
    json.dump(manifest, fh, indent=2, sort_keys=True)
    fh.write("\n")
PY
echo "Backup written to $DEST (manifest.json has the SHA-256 of each dump)."
