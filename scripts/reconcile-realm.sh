#!/bin/bash
# reconcile-realm.sh — bring the live Keycloak realm's clients and protocol
# mappers in line with the rendered realm template, without deleting the realm
# (or any enrolled accounts). Idempotent: a second run changes nothing.
#
# Covers: missing clients (e.g. a new agent identity), changed client settings /
# attributes / mappers, and rotated client secrets. Leaves users, extra clients/
# mappers, realm roles and key providers untouched (realm signing-key/role
# changes still need a re-import; see docs/operator-guide.md). S42.
set -euo pipefail
. "$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)/lib.sh"
cd "$(dirname "$0")/.."
ENV_FILE=.env
[ -f "$ENV_FILE" ] || { echo "no $ENV_FILE — run ./scripts/setup.sh first" >&2; exit 1; }
set -a
# shellcheck disable=SC1090
. "$ENV_FILE"
set +a
TEMPLATE=deploy/kind/manifests/keycloak/realm.json.tmpl
RENDERED=$(mktemp)
trap 'rm -f "$RENDERED"' EXIT
python3 scripts/render.py "$TEMPLATE" > "$RENDERED"
kubectl -n agent-platform exec -i -c api deploy/api -- python -m app.api.realm_reconcile < "$RENDERED"
