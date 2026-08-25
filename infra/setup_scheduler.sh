#!/usr/bin/env bash
# infra/setup_scheduler.sh
#
# One-time (but idempotent — safe to re-run) setup for the Cloud
# Scheduler job that drives the nightly topic-performance mart rebuild
# and reverse-ETL (DE-6 / D4 in docs/de.phase2.md). Requires gcloud
# auth against aitutorproject-197c3.

set -euo pipefail

PROJECT="aitutorproject-197c3"
REGION="us-central1"
JOB="refresh-user-stats"
# Same compute SA and run.app URL as infra/setup_queue.sh — one
# service account, one Cloud Run service; not worth a second identity.
SA="285361659733-compute@developer.gserviceaccount.com"
BASE_URL="https://ai-tutor-backend-285361659733.us-central1.run.app"

gcloud services enable cloudscheduler.googleapis.com bigquery.googleapis.com \
  --project "$PROJECT"

# BQ roles for the job: jobUser runs queries; dataEditor creates the
# mart dataset/table and reads firestore_export. Project-level is
# broader than dataset ACLs, but the mart dataset doesn't exist until
# the first run, so a dataset-scoped grant can't be issued yet —
# acceptable at this scale.
gcloud projects add-iam-policy-binding "$PROJECT" \
  --member="serviceAccount:$SA" --role="roles/bigquery.jobUser"
gcloud projects add-iam-policy-binding "$PROJECT" \
  --member="serviceAccount:$SA" --role="roles/bigquery.dataEditor"

# Scheduler (unlike Cloud Tasks queues) requires schedule/uri at create
# time, so create and update share one flag set instead of a bare
# create + separate update — describe just picks which verb to run.
# nightly 03:00 Central: after the day's activity, before morning use
JOB_FLAGS=(
  --location="$REGION" --schedule="0 3 * * *" --time-zone="America/Chicago"
  --uri="$BASE_URL/internal/jobs/refresh-user-stats" --http-method=POST
  --oidc-service-account-email="$SA" --oidc-token-audience="$BASE_URL"
  --attempt-deadline=320s
)

if gcloud scheduler jobs describe "$JOB" --location="$REGION" >/dev/null 2>&1; then
  gcloud scheduler jobs update http "$JOB" "${JOB_FLAGS[@]}"
else
  gcloud scheduler jobs create http "$JOB" "${JOB_FLAGS[@]}"
fi
# --attempt-deadline=320s keeps Cloud Run's own 300s timeout the
# binding constraint (same rationale as the Dockerfile gunicorn note).
# The SA's serviceAccountUser-on-itself grant for OIDC minting already
# exists from setup_queue.sh; Scheduler's own service agent is granted
# automatically when the API is enabled. No retry config — the nightly
# cadence is the retry, and DE-4 adds the stuck-run alert.

echo "Done. Manual trigger: gcloud scheduler jobs run $JOB --location=$REGION"
