#!/usr/bin/env bash
# infra/enable_queue.sh
#
# Step 2 of DE-3 ingestion wiring: point the deployed backend at the
# queue that setup_queue.sh creates.
#
# This is a script rather than a runbook line because the manual
# version (docs/Deployment.md, "Cloud Tasks queue") was never run:
# prod silently served the retry-less in-process thread fallback from
# 2026-08-04 to 2026-09-15, stranding documents at "extracting" when
# Cloud Run throttled CPU after the response returned.
#
# Idempotent. Re-running when already wired is a no-op update.

set -euo pipefail

PROJECT="aitutorproject-197c3"
REGION="us-central1"
SERVICE="ai-tutor-backend"
QUEUE="process-document"

# Wiring the backend to a missing queue fails closed on every
# upload, so refuse rather than half-apply.
if ! gcloud tasks queues describe "$QUEUE" --location="$REGION" \
      --project="$PROJECT" >/dev/null 2>&1; then
  echo "ERROR: queue '$QUEUE' not found in $REGION." >&2
  echo "       Run infra/setup_queue.sh first." >&2
  exit 1
fi

# Capture the rollback target before mutating, not after.
PREV_REVISION=$(gcloud run services describe "$SERVICE" \
  --region "$REGION" --project "$PROJECT" \
  --format="value(status.latestReadyRevisionName)")

echo "Queue found.  Rollback target revision: $PREV_REVISION"
echo "Setting TASKS_QUEUE=$QUEUE on $SERVICE ..."

gcloud run services update "$SERVICE" \
  --region "$REGION" --project "$PROJECT" \
  --update-env-vars "TASKS_QUEUE=$QUEUE"

# TASKS_MAX_ATTEMPTS is deliberately left unset: the code default
# (5) already matches the queue, and a second copy would drift.
# verify_ingestion_wiring.sh asserts the two agree instead.

cat <<EOF

Done. Backend now enqueues instead of threading.

Verify:   bash infra/verify_ingestion_wiring.sh
Rollback: gcloud run services update $SERVICE --region $REGION \\
            --project $PROJECT --remove-env-vars TASKS_QUEUE
          (or: gcloud run services update-traffic $SERVICE \\
            --region $REGION --to-revisions $PREV_REVISION=100)
EOF
