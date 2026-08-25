-- DE-6: pre-publish data-quality gate. One row per assertion; the job
-- (features/progress/jobs.py) treats any failing_rows > 0 as a gate
-- failure and aborts BEFORE writing the mart — "fail the publish, keep
-- last good." Row-parity with Firestore can't be expressed here (SQL
-- can't reach Firestore) and lives in the job instead, alongside
-- reconcile_quiz_attempts.sql for the staging-side count.

WITH staging AS (
  SELECT *
  FROM `aitutorproject-197c3.firestore_export.v_quiz_attempts`
)
SELECT 'null_keys' AS assertion, COUNT(*) AS failing_rows
FROM staging
WHERE user_id IS NULL OR topic IS NULL OR attempted_at IS NULL

UNION ALL

-- percentage NULL fails deliberately: the live-scan fallback would
-- KeyError on such a doc today, so NULL here means a malformed writer,
-- not an acceptable row.
SELECT 'percentage_bounds', COUNT(*)
FROM staging
WHERE percentage IS NULL OR percentage < 0 OR percentage > 100

UNION ALL

-- dedup effectiveness: the staging window function already guarantees
-- this; asserting it catches a future edit that breaks that guarantee
SELECT 'duplicate_attempt_ids', COUNT(*) - COUNT(DISTINCT attempt_id)
FROM staging
