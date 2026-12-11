# Observability — logs, lineage, alerts, SLOs

DE-4 implements D7 (in-pipeline DQ gate) and D8 (structured logs, lineage,
log-based alerts, SLO + stuck-doc reconciler).

Before this, "how do you know your pipeline is healthy?" had no answer:
observability was ~120 `print()` sites — greppable prose, not queryable data.
There was no per-run lineage record, no metric, no alert, and one honest gap in
the state machine: a container killed between task retries could leave a
document in `processing` / `extracting` / `embedding` / `storing` forever with
nothing noticing. That gap was not hypothetical — production served a
retry-less thread fallback from 2026-08-04 to 2026-09-15 and stranded real
documents at `extracting`.

## How a log line becomes a metric

`observability/logging_config.py` attaches one JSON stdout handler to the
private `aitutor` parent logger. Cloud Run parses single-line JSON on stdout
into `jsonPayload` and honors a `severity` key, so no logging client library is
needed and there are zero new pip dependencies.

```python
from observability.logging_config import get_logger
log = get_logger(__name__)

log.error("Document processing failed", extra={"event": {
    "event_type": "document_processing_failed",
    "doc_id": doc_id, "stage": stage, "error": message,
}})
```

Every line carries `severity`, `logger` (`aitutor.<module>`) and `message`; the
`event` dict merges in flat, so alert filters read `jsonPayload.event_type`
directly. `jsonPayload.logger` is the emitter filter.

Two implementation details are load-bearing rather than incidental:

- The handler resolves `sys.stdout` **at emit time**. A plain
  `StreamHandler(sys.stdout)` binds the stream at construction, and pytest swaps
  `sys.stdout` per test — an early-bound handler is invisible to both `capsys`
  and `capfd` while still looking correct in a manual run.
- `get_logger()` **configures on first call**. The two test files carrying the
  pinned JSON-line assertions build a bare Flask app and never call
  `create_app()`. With `propagate=False` and no handler, logging falls through
  to `logging.lastResort`, which writes unformatted text to *stderr* — Cloud Run
  still ingests it, but no `jsonPayload.event_type` filter ever matches.

`propagate=False` also severs pytest's `caplog` (it hangs off the root logger),
so every DE-4 log test uses `capsys`. That is deliberate: `caplog` holds
`LogRecord`s, not the formatted JSON line, and the JSON line is the contract.

## Event registry

| event_type | emitter | severity | alerted |
|---|---|---|---|
| `quiz_attempt_persist_failed` | `features/quizgen/routes.py` · `score_quiz` | ERROR | yes |
| `user_stats_refresh_failed` | `features/progress/jobs.py` · `refresh_user_stats` | ERROR | yes |
| `document_processing_failed` | `features/upload/firebase_storage.py` · `mark_document_error` | ERROR | yes |
| `stalled_documents_found` | `features/upload/tasks.py` · `reconcile_stalled_task` | ERROR | yes |
| `feature_load_failed` | `app.py` · `create_app` | ERROR | no — Logs Explorer is enough at this scale |
| `pipeline_stage_completed` | `observability/lineage.py` · `PipelineRun.stage` | INFO | no |

`event_type` is reserved for these six strings. Converted log lines do not
invent per-line event types; they carry `doc_id` (and the run's `trigger`,
`attempt` and open `stage` when emitted through `PipelineRun.log`).

`document_processing_failed` covers four populations — pipeline-stage failures,
quality-gate failures, task/infra failures, and reconciler findings.
`jsonPayload.stage` is the discriminator.

**Deliberate fan-out.** One stalled document produces its own
`document_processing_failed` *and* contributes to one `stalled_documents_found`
summary, so a reconciler tick fires two alert policies. The per-doc events are
the audit trail; the summary is the alert. "No double lines" means no two
emitters for the *same* event string — not one event per failure class. Do not
"fix" this.

**There is no second reconciliation job.** D8's "daily Firestore-vs-staging
reconciliation; alert on mismatch" is already implemented by DE-6's nightly
gate, which emits `user_stats_refresh_failed` on parity failure. The alert on
that string closes the item.

## `pipeline_runs` — one record per processing attempt

Written only by `observability/lineage.py` via the Admin SDK. `firestore.rules`
needs no change: no match block plus default deny already covers it.

| field | type / values |
|---|---|
| `docId` | str — the Firestore `documents` id |
| `fileName` | str |
| `trigger` | `upload` \| `ocr_confirm` \| `backfill` (`ALLOWED_TRIGGERS`) |
| `attempt` | int — PRIOR attempts; 0 on first delivery |
| `outcome` | `ready` \| `pending_review` \| `error` \| `stalled` |
| `stages` | `{stageKey: int ms}` — keys from the STATUS vocabulary |
| `errorStage` | `extraction` \| `embedding` \| `storage` \| `quality` \| `stalled` \| `task` |
| `errorMessage` | str \| None |
| `chunkCount` / `vectorCount` | int \| None |
| `startedAt` | tz-aware datetime |
| `finishedAt` | `SERVER_TIMESTAMP` |
| `durationMs` | int — total wall clock; always >= `sum(stages)` |

This table is DE-7's read contract. Keep it stable.

**Two stage vocabularies, on purpose.** `stages` keys use the *status*
vocabulary (`extracting` / `embedding` / `storing`) because that is what the
frontend's progress UI subscribes to. `errorStage` uses `mark_document_error`'s
*failure* vocabulary (`extraction` / `embedding` / `storage` / `quality` /
`stalled` / `task`). They genuinely differ — `pipeline.py` writes status
`"extracting"` and stage `"extraction"` for the same phase. Do not unify them:
`documents.error.stage` is rendered to users
(`ProcessingStatus.jsx` renders `Error during {pipelineError.stage}:`).

**One write per run, at the terminal outcome.** Cheaper than four, atomic, and
a container killed mid-run leaves no half-record. The honest cost — a killed
run writes nothing at all — is paid for by measuring the ingestion SLO over
`documents` rather than `pipeline_runs`, and by having the reconciler write an
`outcome: "stalled"` record. A `pipeline_runs`-only p95 would be
survivor-biased in the optimistic direction and could report compliance on a
day the SLO was violated.

`finish()` is always called **after** a `with run.stage(...)` block has closed.
Python evaluates a return expression before `__exit__` runs, so a `finish()`
lexically inside a stage body silently drops the stage the run died in.

The two entry points legitimately produce differently-shaped `stages` maps:
`process_confirmed_ocr_text` has no `extracting` stage, because the text is
already confirmed. Queries must tolerate that.

## Data quality gate (D7)

`embeddings/quality.py` runs between embed and store, in both entry points.
Checks: `chunk_count > 0`; non-blank text; `len(text) <= MAX_CHARACTERS`; an
`embedding` of exactly `VECTOR_SIZE` (1536); no NaN; not an all-zero vector.
Both ceilings are imported from the modules that own them, never re-declared.

A violation becomes `mark_document_error(stage="quality")` — the same error
state machine users already see — and a `pipeline_runs` record with
`errorStage: "quality"`.

Note: `MAX_CHARACTERS` is the Unstructured structural ceiling (default 1500),
while `chunk_text` uses `DEFAULT_CHUNK_SIZE = 500`. 500 < 1500, so the gate is
correct today — but setting `CHUNK_MAX_CHARACTERS` below 500 would fail every
OCR-confirmed document while the chunker behaves exactly as designed.

## Stuck-document reconciler

Cloud Scheduler POSTs `/internal/tasks/reconcile-stalled` every 15 minutes
behind the same OIDC gate as the task handler. Any document in
`NON_TERMINAL_STATUSES` whose `statusUpdatedAt` (falling back to `uploadedAt`)
is older than `STALLED_AFTER_MINUTES` is marked `error(stage="stalled")`.

`pending_review` is deliberately excluded — it waits on a human, which makes it
terminal for SLO purposes even though processing later resumes into
`embedding → storing → ready`.

`STALLED_AFTER_MINUTES` (default 30, unset on Cloud Run) must exceed a
**single** attempt's Cloud Run timeout (300s), not the whole retry window: each
retry restamps `statusUpdatedAt`, so the age clock resets per attempt. Tuning
it below ~10 minutes starts erroring healthy in-flight retries.

Detection bound, stated honestly: 30-minute threshold + <=15-minute cadence +
~5-minute alert window means email at most ~50 minutes after upload, and
<=20 minutes after the 30-minute SLO bound is violated.

`/internal/**` is **not** proxied by `docent.study` — `firebase.json` rewrites
only `/api/**`. A curl against the public domain returns the SPA's `index.html`
with HTTP 200, which looks like success and is not. Verify against
`https://ai-tutor-backend-285361659733.us-central1.run.app`.

## SLOs

### Ingestion

> 95% of **uploads** reach a terminal state (`ready` | `pending_review` |
> `error`) within 5 minutes; no document non-terminal for more than 30 minutes
> without an alert.

The second half is enforced structurally, not measured: the reconciler plus the
`stalled_documents_found` policy.

**Denominator: `documents`, not `pipeline_runs`.** Measured as `uploadedAt` →
first terminal `statusUpdatedAt`. `pipeline_runs` supplies the per-stage
breakdown and the in-pipeline p95 only.

What a `pipeline_runs`-only query **cannot** see:

- enqueue failures — `features/upload/routes.py` marks `error(stage="task")`
  with the pipeline never invoked, so no run record exists;
- killed containers, which write no record at the terminal point;
- documents deleted between enqueue and delivery (`tasks.py` returns `missing`).

An "attempt" is one invocation of a pipeline entry point. Infra failures
*before* the entry point produce no lineage record by design —
`mark_document_error(stage="task")` plus `document_processing_failed` is their
record.

One image or audio document produces **at least two** run records
(`pending_review`, then the `ocr_confirm` run), so an end-to-end join must use
the run whose outcome is terminal, not the first one.

```bash
cd backend && ./venv/bin/python - <<'PY'
from datetime import datetime, timedelta, timezone
from security.firebase_admin_config import db

since = datetime.now(timezone.utc) - timedelta(days=7)
TERMINAL = {"ready", "pending_review", "error"}

durations = []
for snap in db.collection("documents").where("uploadedAt", ">=", since).stream():
    doc = snap.to_dict() or {}
    if doc.get("status") not in TERMINAL:
        continue
    started, ended = doc.get("uploadedAt"), doc.get("statusUpdatedAt")
    if started and ended:
        durations.append((ended - started).total_seconds())

durations.sort()
if durations:
    n = len(durations)
    print(f"n={n}  p50={durations[n // 2]:.1f}s  max={durations[-1]:.1f}s")
    print(f"within 5 min: {sum(d <= 300 for d in durations) / n:.1%}")
PY
```

Per-stage breakdown, from `pipeline_runs`:

```bash
cd backend && ./venv/bin/python - <<'PY'
from collections import defaultdict
from security.firebase_admin_config import db

by_stage = defaultdict(list)
outcomes = defaultdict(int)
for snap in db.collection("pipeline_runs").stream():
    run = snap.to_dict() or {}
    outcomes[run.get("outcome")] += 1
    for stage, ms in (run.get("stages") or {}).items():
        by_stage[stage].append(ms)

print(dict(outcomes))
for stage, values in by_stage.items():
    values.sort()
    print(f"{stage}: n={len(values)} p50={values[len(values) // 2]}ms max={values[-1]}ms")
PY
```

**Measured values: TBD — see DE-7's synthetic load test.** Do not publish a
percentile from real traffic: ~20 users is too small, and a p95 over ~10 samples
is just the second-slowest run. Record the observed run *count* plus p50/max,
labeled `n=<N>, too small for a percentile`.

### Event delivery

> Zero scored quizzes without a durable `quiz_attempts` document; nightly
> Firestore-vs-staging parity reconciliation, alerting on mismatch.

Alerts: `quiz_attempt_persist_failed` and `user_stats_refresh_failed`.

The measurement query already exists in-repo. DE-6's nightly gate compares
`backend/warehouse/reconcile_quiz_attempts.sql` (the BigQuery staging count)
against the Firestore aggregate — the two numbers `features/progress/jobs.py`
compares nightly, runnable on demand:

```bash
cd backend && ./venv/bin/python - <<'PY'
from google.cloud import bigquery
from security.firebase_admin_config import db

sql = open("warehouse/reconcile_quiz_attempts.sql").read()
staging = list(bigquery.Client().query(sql).result())[0].staging_rows
firestore_count = db.collection("quiz_attempts").count().get()[0][0].value

print(f"firestore={firestore_count}  staging={staging}  delta={firestore_count - staging}")
PY
```

## Setup

`bash infra/setup_monitoring.sh` — idempotent, needs gcloud auth on
`aitutorproject-197c3`. Creates four log-based metrics, the email channel, four
alert policies from `infra/policies/*.json`, and the `*/15` reconciler job.

Run it **before** deploying: log-based metrics only count entries written after
the metric exists. Between the script and the deploy, the Scheduler job fires
against a 404 — harmless, since a 404 carries no `jsonPayload.event_type`.

The metric filters deliberately omit `resource.type` so `gcloud logging write`
can exercise the alert path end to end. The cost: a stray test entry can keep an
incident open.

## Follow-ups (not DE-4)

- **Shared OIDC extraction.** `_verify_oidc` was extracted within
  `features/upload/tasks.py` only. `features/progress/jobs.py` still carries its
  own copy; a shared `security/oidc.py` is blocked on that file's tests pinning
  jobs-module patch targets.
- **~57 remaining `print()` sites.** CLI tools where print *is* the UI are
  correct as-is; `quizgen/integrity_service.py`, `integrity_logger.py`,
  `topic_classifier.py`, `summarizer/*` and `rooms/*` are genuine follow-ups.
  `security/firebase_admin_config.py` keeps its print — it can run before
  logging is configured.
- **Positional `.where()` deprecation.** Every query in this repo is positional;
  `google-cloud-firestore` 2.26.0 warns per call. A repo-wide migration, not a
  one-call-site change.
- **Python 3.10.0 loses `google-api-core` support on 2026-10-04** and
  `backend/Dockerfile` pins `python:3.10-slim`, so the break would surface in the
  prod image rather than locally.
- **`src/components/.../StatusPill.jsx` is dead code** — imported by nothing. The
  live status renderer is `DocumentCard.jsx`.
- **DE-7 should delete `backend/tools/redrive_stranded.py`'s `find_stranded()`**
  and import `find_stalled_documents` from `features/upload/firebase_storage.py`
  instead. The two are the same query; DE-4 ships the canonical one.
- **Several pre-existing pipeline tests reach production Firestore.**
  `backend/conftest.py`'s guard blocks the new lineage seam outright, but
  `firebase_storage._get_firebase` is left unblocked because
  `embeddings/tests/test_pipeline.py` and `test_ocr_embedding.py` call it
  unpatched today. Running `pytest embeddings/tests/` in isolation now reports a
  teardown error naming those tests — that is the guard working, not a
  regression.
