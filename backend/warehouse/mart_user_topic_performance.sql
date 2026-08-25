-- DE-6: nightly topic-performance mart, rebuilt by
-- /internal/jobs/refresh-user-stats after the DQ gate passes (see
-- dq_assertions.sql). Reverse-ETL'd to Firestore user_stats/{uid} —
-- the app never queries BigQuery synchronously. See warehouse/README.md.

CREATE SCHEMA IF NOT EXISTS `aitutorproject-197c3.mart`
  OPTIONS (location = 'us');

-- Clustered by user_id (not day-partitioned): a full CREATE OR REPLACE
-- rebuild every night gets no pruning benefit from a partition spec,
-- and a partition column is one more property that can never change.
-- user_id clustering happens here because it's a real typed column —
-- the changelog table only has document_id (see README "Design notes").
CREATE OR REPLACE TABLE `aitutorproject-197c3.mart.user_topic_performance`
CLUSTER BY user_id AS
SELECT
  user_id,
  topic,
  COUNT(*)                  AS attempts,
  -- mirrors analyze_performance: display value rounded to 2 (TRAP H)
  ROUND(AVG(percentage), 2) AS avg_pct,
  MAX(attempted_at)         AS last_attempt_at,
  -- UNROUNDED avg vs WEAK_THRESHOLD=70 (progress/services.py:4) — the
  -- two must agree or the fast path and the live-scan fallback disagree
  AVG(percentage) < 70      AS is_weak
FROM `aitutorproject-197c3.firestore_export.v_quiz_attempts`
-- schema_version is deliberately not filtered — pre-DE-1 rows carry
-- NULL and must still count (staging_quiz_attempts.sql TRAP E).
-- DQ gate aborts on null keys first; this filter just stops a manual
-- standalone run of this file from ever publishing NULL-keyed rows.
WHERE user_id IS NOT NULL
  AND topic IS NOT NULL
GROUP BY user_id, topic
