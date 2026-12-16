#!/bin/bash
# =============================================================================
# nightly-evals.sh — run the live evals against the running platform's model.
#
# The live evals ask the real model (Ollama via the gateway) how the agent
# behaves; they are deliberately not in hosted PR CI (S5) because they need a
# model and are non-deterministic. This script is what the nightly workflow (or
# a local cron/launchd job) runs: it executes the live suite in an agent pod,
# records the per-case result, and fails when the pass count drops below
# NIGHTLY_EVAL_MIN_PASS (default 5).
#
# Usage: ./scripts/nightly-evals.sh
# Env:   NIGHTLY_EVAL_MIN_PASS (default 5), AGENT_POD (default first agent pod)
# =============================================================================
set -euo pipefail
. "$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)/lib.sh"
cd "$(dirname "$0")/.."

NS=agent-platform
MIN_PASS="${NIGHTLY_EVAL_MIN_PASS:-5}"
POD="${AGENT_POD:-}"
if [ -z "$POD" ]; then
  POD=$(kubectl -n "$NS" get pods -l app=agent -o jsonpath='{.items[0].metadata.name}')
fi
[ -n "$POD" ] || { echo "no agent pod found — is the cluster up?" >&2; exit 2; }
kubectl -n "$NS" wait --for=condition=Ready "pod/$POD" --timeout=60s >/dev/null

MODEL=$(kubectl -n "$NS" get configmap llm-config -o jsonpath='{.data.LLM_PROVIDER}/{.data.OLLAMA_MODEL}{.data.LLM_MODEL}' 2>/dev/null || true)
echo "Live evals on $POD (model: ${MODEL:-unknown})..."

RAW=$(mktemp)
ERR=$(mktemp)
trap 'rm -f "$RAW" "$ERR"' EXIT
RC=0
kubectl -n "$NS" exec "$POD" -c agent -- python -m app.agent.evals --live --json >"$RAW" 2>"$ERR" || RC=$?

python3 - "$RAW" "$ERR" "$MIN_PASS" "$RC" "${GITHUB_STEP_SUMMARY:-}" "$MODEL" <<'PY'
import json, os, sys

raw_path, err_path, min_pass, rc, summary_path, model = sys.argv[1:]
with open(raw_path, encoding="utf-8", errors="replace") as fh:
    raw = fh.read()
payload = None
for line in raw.splitlines():
    if line.startswith("EVALS_JSON "):
        try:
            payload = json.loads(line[len("EVALS_JSON "):])
        except ValueError:
            pass
if payload is None:
    sys.stderr.write(f"live evals produced no report (exec exit {rc}):\n")
    sys.stderr.write((raw + open(err_path, errors="replace").read())[-2000:] + "\n")
    raise SystemExit(2)
threshold = int(min_pass or "5")
passed, total = int(payload["passed"]), int(payload["total"])
lines = [f"live evals ({model or 'unknown model'}): {passed}/{total} passed (threshold {threshold})"]
for case in payload["cases"]:
    lines.append(f"  {'PASS' if case['ok'] else 'FAIL'}  {case['name']}: {case['detail']}")
if summary_path:
    with open(summary_path, "a", encoding="utf-8") as fh:
        fh.write("## Nightly live evals\n\n")
        fh.write(f"**{passed}/{total} passed** (threshold {threshold}), model `{model or 'unknown'}`\n\n")
        fh.write("| Case | Result | Detail |\n| --- | --- | --- |\n")
        for case in payload["cases"]:
            detail = str(case["detail"]).replace("|", "\\|")
            fh.write(f"| {case['name']} | {'PASS' if case['ok'] else 'FAIL'} | {detail} |\n")
print("\n".join(lines))
if passed < threshold:
    print(f"FAIL: {passed} < threshold {threshold}")
    raise SystemExit(1)
print(f"OK: {passed} >= threshold {threshold}")
PY
