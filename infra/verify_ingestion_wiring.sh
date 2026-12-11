#!/usr/bin/env bash
# infra/verify_ingestion_wiring.sh
#
# Asserts the DE-3 ingestion path is actually wired in production.
#
# This is the control that was missing. setup_queue.sh and the
# Deployment.md runbook both "completed" on 2026-08-04 while the
# queue was never created and TASKS_QUEUE was never set — nothing
# checked, and the changelog recorded success either way.
#
# Read-only. Exits non-zero if any assertion fails, so it can gate a
# deploy. Checks 1-3 need authenticated gcloud, which DE-8's CI will
# not have (it declines WIF) — run this after deploying, not in CI,
# until a deploy identity exists.

set -uo pipefail

PROJECT="aitutorproject-197c3"
REGION="us-central1"
SERVICE="ai-tutor-backend"
QUEUE="process-document"
RUN_URL="https://ai-tutor-backend-285361659733.us-central1.run.app"
REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"

FAILURES=0
pass() { printf '  \033[32mPASS\033[0m  %s\n' "$1"; }
fail() { printf '  \033[31mFAIL\033[0m  %s\n' "$1"; FAILURES=$((FAILURES + 1)); }
warn() { printf '  \033[33mWARN\033[0m  %s\n' "$1"; }

echo "Verifying ingestion wiring for $SERVICE ($PROJECT/$REGION)"
echo

# ── 1. The queue exists ──────────────────────────────────────────
QUEUE_STATE=$(gcloud tasks queues describe "$QUEUE" --location="$REGION" \
  --project="$PROJECT" --format="value(state)" 2>/dev/null || true)

if [ -z "$QUEUE_STATE" ]; then
  fail "queue '$QUEUE' does not exist — run infra/setup_queue.sh"
elif [ "$QUEUE_STATE" != "RUNNING" ]; then
  fail "queue '$QUEUE' exists but state=$QUEUE_STATE (expected RUNNING)"
else
  pass "queue '$QUEUE' exists and is RUNNING"
fi

# ── 2. Queue retry config agrees with the handler's constant ─────
# The handler's final-attempt detection is wrong if these drift,
# so compare against the source default rather than duplicating it.
CODE_ATTEMPTS=$(sed -nE \
  's/.*getenv\("TASKS_MAX_ATTEMPTS", *"([0-9]+)"\).*/\1/p' \
  "$REPO_ROOT/backend/features/upload/tasks.py" | head -1)
QUEUE_ATTEMPTS=$(gcloud tasks queues describe "$QUEUE" --location="$REGION" \
  --project="$PROJECT" --format="value(retryConfig.maxAttempts)" 2>/dev/null || true)

if [ -z "$QUEUE_ATTEMPTS" ]; then
  warn "could not read queue retryConfig (queue missing?)"
elif [ "$CODE_ATTEMPTS" != "$QUEUE_ATTEMPTS" ]; then
  fail "max-attempts drift: code=$CODE_ATTEMPTS queue=$QUEUE_ATTEMPTS"
else
  pass "max-attempts agree (code=$CODE_ATTEMPTS queue=$QUEUE_ATTEMPTS)"
fi

# ── 3. The deployed service is pointed at the queue ──────────────
# Without this the code silently takes its thread fallback, which
# has no retries and dies under post-response CPU throttling.
RUN_QUEUE=$(gcloud run services describe "$SERVICE" --region "$REGION" \
  --project "$PROJECT" --format=json 2>/dev/null | python3 -c '
import json, sys
try:
    d = json.load(sys.stdin)
except Exception:
    sys.exit(0)
for e in d["spec"]["template"]["spec"]["containers"][0].get("env", []):
    if e["name"] == "TASKS_QUEUE":
        print(e.get("value", ""))
' || true)

if [ -z "$RUN_QUEUE" ]; then
  fail "TASKS_QUEUE not set on $SERVICE — thread fallback is live"
elif [ "$RUN_QUEUE" != "$QUEUE" ]; then
  fail "TASKS_QUEUE=$RUN_QUEUE but queue is '$QUEUE'"
else
  pass "TASKS_QUEUE=$RUN_QUEUE set on $SERVICE"
fi

# ── 4. The task endpoint still refuses unsigned callers ──────────
# It is public on *.run.app by design; OIDC is the only gate.
OIDC_CODE=$(curl -s -o /dev/null -w "%{http_code}" --max-time 20 \
  -X POST "$RUN_URL/internal/tasks/process-document" \
  -H "Content-Type: application/json" \
  -d '{"doc_id":"verify-probe","trigger":"upload"}' 2>/dev/null || echo "000")

if [ "$OIDC_CODE" = "403" ]; then
  pass "task endpoint rejects unsigned POST (403)"
else
  fail "task endpoint returned $OIDC_CODE for unsigned POST (want 403)"
fi

# ── 5. Qdrant reachable — retried, because it idle-suspends ──────
# A suspended cluster resets the first connections, then wakes; one
# failed probe is not an outage (it cost Report.pdf on 2026-09-03).
if [ -f "$REPO_ROOT/.env" ]; then
  set -a; . "$REPO_ROOT/.env" >/dev/null 2>&1 || true; set +a
fi

if [ -n "${QDRANT_URL:-}" ] && [ -n "${QDRANT_API_KEY:-}" ]; then
  QDRANT_CODE="000"
  for _ in 1 2 3 4 5; do
    QDRANT_CODE=$(curl -s -o /dev/null -w "%{http_code}" --max-time 15 \
      -H "api-key: $QDRANT_API_KEY" "$QDRANT_URL/collections" 2>/dev/null || echo "000")
    [ "$QDRANT_CODE" = "200" ] && break
  done
  if [ "$QDRANT_CODE" = "200" ]; then
    pass "Qdrant reachable (200)"
  else
    fail "Qdrant unreachable after 5 attempts (last=$QDRANT_CODE)"
  fi
else
  warn "QDRANT_URL/QDRANT_API_KEY not in env — skipped Qdrant check"
fi

echo
if [ "$FAILURES" -eq 0 ]; then
  echo "All wiring checks passed."
  exit 0
fi
echo "$FAILURES check(s) failed."
exit 1
