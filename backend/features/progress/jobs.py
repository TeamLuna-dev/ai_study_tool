"""
jobs.py
Nightly reverse-ETL: quality-gated topic-performance mart → Firestore
user_stats (DE-6 / D4 in docs/de.phase2.md).

Cloud Scheduler POSTs an OIDC-signed request nightly (03:00 America/
Chicago). The gate runs BEFORE any write: BigQuery DQ assertions, then
a Firestore-vs-staging row-parity check. Any failure aborts with
nothing written — "fail the publish, keep last good" falls out of
plain ordering; there is no snapshot/rollback machinery. On success:
rebuild mart.user_topic_performance, then reverse-ETL per-user
aggregates into user_stats/{uid} and delete stale docs for users who
no longer appear in the mart.

This file only ever WRITES the cache. /api/progress/weak-topics reads
it (features/progress/services.py get_user_stats), falling back to the
live collection scan when the doc is absent.
"""

import os

from flask import Blueprint, jsonify, request
from firebase_admin import firestore

from security.firebase_admin_config import db
from observability.logging_config import get_logger

log = get_logger(__name__)

# Aliased so flask's `request` above is never shadowed — same pattern
# as features/upload/tasks.py.
from google.oauth2 import id_token as google_id_token
from google.auth.transport import requests as google_requests

# ---------------------------------------------------------------------------
# Config — reads the EXISTING tasks.py env names rather than minting new
# ones: one compute service account, one Cloud Run URL, same physical facts.
# ---------------------------------------------------------------------------
GCP_PROJECT = os.getenv("GCP_PROJECT", "aitutorproject-197c3")
TASKS_SERVICE_ACCOUNT = os.getenv(
    "TASKS_SERVICE_ACCOUNT",
    "285361659733-compute@developer.gserviceaccount.com",
)
TASK_HANDLER_BASE_URL = os.getenv(
    "TASK_HANDLER_BASE_URL",
    "https://ai-tutor-backend-285361659733.us-central1.run.app",
)
# Same rationale as tasks.py: default false so an unset env var in a
# deployed environment never silently skips OIDC verification.
DEV_MODE = os.getenv("DEV_MODE", "false").lower() == "true"

WAREHOUSE_DIR = os.path.join(os.path.dirname(__file__), "..", "..", "warehouse")

jobs_bp = Blueprint("jobs", __name__)


def _read_sql(filename):
    # Runs exactly the SQL reviewed in the repo — no inline copies that
    # could silently drift from what's checked in.
    with open(os.path.join(WAREHOUSE_DIR, filename)) as f:
        return f.read()


@jobs_bp.route("/refresh-user-stats", methods=["POST"])
def refresh_user_stats():
    """
    Cloud Scheduler push target. Publicly reachable (--allow-unauthenticated;
    /internal/** is never proxied by docent.study), so OIDC verification is
    the gate and MUST run before anything else — same shape as
    features/upload/tasks.py's process_document_task.
    """
    # ── 1. Verify the caller is Cloud Scheduler's service account ──────
    if not DEV_MODE:
        auth_header = request.headers.get("Authorization", "")
        if not auth_header.startswith("Bearer "):
            return jsonify({"error": "Missing bearer token."}), 403

        token = auth_header.split("Bearer ")[1].strip()
        try:
            claims = google_id_token.verify_oauth2_token(
                token, google_requests.Request(), audience=TASK_HANDLER_BASE_URL
            )
        except ValueError as exc:
            return jsonify({"error": f"Invalid OIDC token: {exc}"}), 403

        if (
            claims.get("email") != TASKS_SERVICE_ACCOUNT
            or not claims.get("email_verified")
        ):
            return jsonify({"error": "Unrecognized caller."}), 403

    # Lazy import — google-cloud-bigquery must never become an app-boot
    # dependency (same guard tasks.py uses for google.cloud.tasks_v2).
    from google.cloud import bigquery

    client = bigquery.Client(project=GCP_PROJECT, location="us")  # dataset loc

    # ── 2. DQ gate — BigQuery assertions, then Firestore row parity ────
    # Short-circuit on purpose: a parity query after an already-failed
    # assertion set would still be a real BQ read for no decision value.
    failures = {}
    for row in client.query(_read_sql("dq_assertions.sql")).result():
        if row.failing_rows > 0:
            failures[row.assertion] = row.failing_rows

    if not failures:
        staging_rows = list(
            client.query(_read_sql("reconcile_quiz_attempts.sql")).result()
        )
        staging_count = staging_rows[0].staging_rows
        # Server-side aggregation, never .stream() — that read pattern
        # is finding F4, the thing this whole ticket moves away from.
        firestore_count = db.collection("quiz_attempts").count().get()[0][0].value
        # Strict equality on purpose: CDC lag (~29s measured in DE-5)
        # can transiently fail this by design. The job aborts, stats
        # stay one night staler, and the next run heals — a tolerance
        # band would be a silent-data-loss allowance in disguise.
        if firestore_count != staging_count:
            failures["row_parity"] = firestore_count - staging_count

    if failures:
        # Load-bearing string — DE-4's log-based alert filters on this
        # verbatim. Do not reword it. "severity" comes from the level;
        # repeating it in the event dict would override the level.
        log.error("User stats refresh failed", extra={"event": {
            "event_type": "user_stats_refresh_failed",
            "failed_assertions": failures,
        }})
        # Nothing below has run yet — the last good mart and user_stats
        # docs survive because these writes simply never happen.
        return jsonify({
            "error": "DQ gate failed",
            "failed_assertions": failures,
        }), 500

    # ── 3. Rebuild the mart ─────────────────────────────────────────────
    client.query(_read_sql("mart_user_topic_performance.sql")).result()

    # ── 4. Reverse-ETL: mart rows → Firestore user_stats/{uid} ─────────
    mart_rows = list(client.query(
        "SELECT user_id, topic, attempts, avg_pct, is_weak "
        "FROM `aitutorproject-197c3.mart.user_topic_performance` "
        "ORDER BY user_id, topic"
    ).result())

    users = {}
    for row in mart_rows:
        # Shape locked to what analyze_performance already returns —
        # zero frontend changes depend on this matching exactly.
        users.setdefault(row.user_id, []).append({
            "topic": row.topic,
            "average_score": row.avg_pct,
            "is_weak": row.is_weak,
        })

    batch = db.batch()
    ops = 0
    for uid, topics in users.items():
        ref = db.collection("user_stats").document(uid)
        # Full replace, not merge — a deleted topic must disappear.
        batch.set(ref, {
            "topics": topics,
            "updated_at": firestore.SERVER_TIMESTAMP,
            "source": "mart.user_topic_performance",
        })
        ops += 1
        if ops >= 400:  # headroom under Firestore's 500-op batch cap
            batch.commit()
            batch = db.batch()
            ops = 0

    # ── 5. Stale cleanup — a user with zero mart rows must not keep
    # serving phantom topics forever ────────────────────────────────
    stale_deleted = 0
    for doc_ref in db.collection("user_stats").list_documents():
        if doc_ref.id not in users:
            batch.delete(doc_ref)
            ops += 1
            stale_deleted += 1
            if ops >= 400:
                batch.commit()
                batch = db.batch()
                ops = 0

    if ops > 0:
        batch.commit()

    log.info("refresh-user-stats complete", extra={"event": {
        "users_updated": len(users),
        "stale_stats_deleted": stale_deleted,
        "mart_rows": len(mart_rows),
    }})
    return jsonify({
        "users_updated": len(users),
        "stale_stats_deleted": stale_deleted,
        "mart_rows": len(mart_rows),
    }), 200
