#!/usr/bin/env bash
# infra/setup_monitoring.sh
#
# One-time (but idempotent — safe to re-run) setup for log-based metrics,
# email alert policies, and the stuck-doc reconciler schedule
# (DE-4 / D8 in docs/de.phase2.md). Requires gcloud auth against
# aitutorproject-197c3.
#
# RUN THIS BEFORE DEPLOYING THE BACKEND. Log-based metrics only count
# entries written AFTER the metric exists, so a metric created after the
# deploy silently misses everything in between.
#
# Between this script and the deploy, the reconcile-stalled-documents job
# fires every 15 minutes against a route that does not exist yet and logs
# a Scheduler failure each time. Harmless — a 404 carries no
# jsonPayload.event_type, so it trips no policy — but do not read the red
# job as a defect and delete it.

set -euo pipefail

PROJECT="aitutorproject-197c3"
REGION="us-central1"
# Same compute SA and run.app URL as infra/setup_queue.sh and
# infra/setup_scheduler.sh — one service account, one Cloud Run service.
SA="285361659733-compute@developer.gserviceaccount.com"
BASE_URL="https://ai-tutor-backend-285361659733.us-central1.run.app"
JOB="reconcile-stalled-documents"
EMAIL="${ALERT_EMAIL:-molinachris7890@gmail.com}"
CHANNEL_NAME="AiTutor alerts"
POLICY_DIR="$(dirname "$0")/policies"

gcloud services enable logging.googleapis.com monitoring.googleapis.com \
  cloudscheduler.googleapis.com --project "$PROJECT"

# ---------------------------------------------------------------------------
# 1. Log-based metrics — one per event string, metric name == event string.
#
# The filters deliberately DO NOT pin resource.type. Pinning it would make
# the alert path untestable, because `gcloud logging write` test entries
# land on the "global" resource rather than cloud_run_revision. The event
# strings are unique to this codebase, so the false-positive surface is
# just our own test entries — at the cost that a stray test entry can keep
# an incident open until it ages out.
# ---------------------------------------------------------------------------
METRICS=(
  quiz_attempt_persist_failed
  user_stats_refresh_failed
  document_processing_failed
  stalled_documents_found
)

for METRIC in "${METRICS[@]}"; do
  if gcloud logging metrics describe "$METRIC" --project "$PROJECT" >/dev/null 2>&1; then
    echo "metric $METRIC already exists — skipping"
  else
    gcloud logging metrics create "$METRIC" --project "$PROJECT" \
      --description="DE-4: count of $METRIC events" \
      --log-filter="severity>=ERROR AND jsonPayload.event_type=\"$METRIC\""
  fi
done

# ---------------------------------------------------------------------------
# 2. Email notification channel — look up by displayName, create if absent.
# ---------------------------------------------------------------------------
CHANNEL_ID="$(gcloud beta monitoring channels list --project "$PROJECT" \
  --filter="displayName='$CHANNEL_NAME'" --format="value(name)" | head -n1)"

if [[ -z "$CHANNEL_ID" ]]; then
  CHANNEL_ID="$(gcloud beta monitoring channels create --project "$PROJECT" \
    --display-name="$CHANNEL_NAME" --type=email \
    --channel-labels="email_address=$EMAIL" --format="value(name)")"
  echo "created notification channel $CHANNEL_ID"
else
  echo "notification channel already exists: $CHANNEL_ID"
fi

# ---------------------------------------------------------------------------
# 3. Alert policies — checked-in JSON with an @CHANNEL_ID@ placeholder.
# All four are D8's "> 0 over 5 minutes".
# ---------------------------------------------------------------------------
for METRIC in "${METRICS[@]}"; do
  POLICY_FILE="$POLICY_DIR/$METRIC.json"
  DISPLAY_NAME="$METRIC > 0"

  EXISTING="$(gcloud alpha monitoring policies list --project "$PROJECT" \
    --filter="displayName='$DISPLAY_NAME'" --format="value(name)" | head -n1)"

  if [[ -n "$EXISTING" ]]; then
    echo "policy for $METRIC already exists — skipping"
    continue
  fi

  TMP_POLICY="$(mktemp)"
  sed "s|@CHANNEL_ID@|$CHANNEL_ID|g" "$POLICY_FILE" > "$TMP_POLICY"
  gcloud alpha monitoring policies create --project "$PROJECT" \
    --policy-from-file="$TMP_POLICY"
  rm -f "$TMP_POLICY"
done

# ---------------------------------------------------------------------------
# 4. Reconciler schedule. Scheduler (unlike Cloud Tasks queues) requires
# schedule/uri at create time, so create and update share one flag set —
# same shape as infra/setup_scheduler.sh.
#
# --oidc-token-audience is the BARE base URL, NOT the full request URI:
# backend/features/upload/tasks.py verifies audience=TASK_HANDLER_BASE_URL,
# which has no path. Using the full URI here 403s every invocation and
# silently disables the stalled-doc alert this ticket exists to build.
# ---------------------------------------------------------------------------
JOB_FLAGS=(
  --location="$REGION" --schedule="*/15 * * * *" --time-zone="America/Chicago"
  --uri="$BASE_URL/internal/tasks/reconcile-stalled" --http-method=POST
  --oidc-service-account-email="$SA" --oidc-token-audience="$BASE_URL"
  --attempt-deadline=320s
)

if gcloud scheduler jobs describe "$JOB" --location="$REGION" >/dev/null 2>&1; then
  gcloud scheduler jobs update http "$JOB" "${JOB_FLAGS[@]}"
else
  gcloud scheduler jobs create http "$JOB" "${JOB_FLAGS[@]}"
fi
# Honest detection bound: a 30-minute stall threshold + a <=15-minute
# cadence + a ~5-minute alert window means email at most ~50 minutes after
# upload, and <=20 minutes after the 30-minute SLO bound is violated.
# No retry config — the next */15 tick IS the retry (same rationale as
# setup_scheduler.sh). Job #2 of Cloud Scheduler's 3 free jobs; still $0.

echo "Done. Verify: gcloud logging metrics list --project $PROJECT"
echo "Manual trigger: gcloud scheduler jobs run $JOB --location=$REGION"
