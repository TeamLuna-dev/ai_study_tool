"""
lineage.py
One Firestore pipeline_runs record per processing attempt
(DE-4 / D8 in docs/de.phase2.md).

A PipelineRun times each stage, emits a pipeline_stage_completed INFO
line as the stage closes, and writes ONE document at terminal outcome.
One write per run (not per stage) is cheaper and atomic: a container
killed mid-run leaves no half-record. The honest cost — a killed run
writes nothing at all — is paid for elsewhere: the SLO is measured over
`documents`, and the stuck-doc reconciler writes an outcome "stalled"
record so the denominator stays honest.

The stage lines survive that case regardless: they are on stdout the
moment each stage closes, whether or not the run ever reaches finish().

See backend/observability/README.md for the field table (DE-7's read
contract) and the two-stage-vocabulary note.
"""

import logging
import os
import time
from contextlib import contextmanager
from datetime import datetime, timezone

from google.cloud.firestore_v1 import SERVER_TIMESTAMP

from observability.logging_config import get_logger

log = get_logger(__name__)

COLLECTION = "pipeline_runs"


def _get_firebase():
    """
    Lazily imports Firebase clients so this module can be imported in
    tests without triggering a real Firebase connection.

    Mirrors features/upload/firebase_storage.py's helper. One level up
    from backend/observability is backend/, which is where
    security/firebase_admin_config.py resolves from.
    """
    import sys

    backend_dir = os.path.join(os.path.dirname(__file__), "..")
    if os.path.abspath(backend_dir) not in sys.path:
        sys.path.insert(0, os.path.abspath(backend_dir))

    from security.firebase_admin_config import db, bucket
    return db, bucket


class PipelineRun:
    """
    Lineage recorder for a single invocation of a pipeline entry point.

    An "attempt" is one invocation. Infra failures BEFORE the entry point
    (enqueue failure, deleted doc) produce no record by design — their
    record is mark_document_error(stage="task") plus the
    document_processing_failed event.
    """

    def __init__(self, doc_id: str, file_name: str, trigger: str, attempt: int = 0):
        self.doc_id = doc_id
        self.file_name = file_name
        self.trigger = trigger
        self.attempt = attempt
        # tz-aware: a naive value writes fine but every later read-back
        # comparison raises TypeError (TRAP F).
        self.started_at = datetime.now(timezone.utc)
        self._started_monotonic = time.monotonic()
        self.stages: dict = {}
        self._open_stage = None

    @contextmanager
    def stage(self, name: str):
        """
        Times a stage block and records int milliseconds under stages[name].

        try/finally, not a bare yield: the extraction stage is the one that
        catches exceptions, and the SLO cares most about the failure runs.
        """
        previous = self._open_stage
        self._open_stage = name
        began = time.monotonic()
        try:
            yield self
        finally:
            duration_ms = int((time.monotonic() - began) * 1000)
            self.stages[name] = duration_ms
            self._open_stage = previous
            log.info("Pipeline stage completed", extra={"event": {
                "event_type": "pipeline_stage_completed",
                "doc_id": self.doc_id,
                "stage": name,
                "duration_ms": duration_ms,
                "attempt": self.attempt,
            }})

    def log(self, level, message: str, **fields) -> None:
        """
        Logs with doc_id, trigger, attempt and the open stage injected.

        This is what makes D8's four-field promise literally true rather
        than aspirational. `level` accepts "INFO"/"WARNING"/"ERROR" or an
        int logging level.
        """
        if isinstance(level, str):
            level = logging.getLevelName(level.upper())

        event = {
            "doc_id": self.doc_id,
            "trigger": self.trigger,
            "attempt": self.attempt,
        }
        if self._open_stage:
            event["stage"] = self._open_stage
        event.update(fields)

        log.log(level, message, extra={"event": event})

    def finish(
        self,
        outcome: str,
        chunk_count: int = None,
        vector_count: int = None,
        error_stage: str = None,
        error_message: str = None,
    ) -> str:
        """
        Writes the run record and returns `outcome` unchanged.

        MUST be called after every `with self.stage(...)` block has closed.
        Python evaluates a return expression before __exit__ runs, so
        `return run.finish(...)` inside a stage body silently drops the
        stage the run died in.
        """
        record = {
            "docId": self.doc_id,
            "fileName": self.file_name,
            "trigger": self.trigger,
            "attempt": self.attempt,
            "outcome": outcome,
            "stages": dict(self.stages),
            "errorStage": error_stage,
            "errorMessage": error_message,
            "chunkCount": chunk_count,
            "vectorCount": vector_count,
            "startedAt": self.started_at,
            "finishedAt": SERVER_TIMESTAMP,
            # Wall clock for the whole run; always >= sum(stages).
            "durationMs": int((time.monotonic() - self._started_monotonic) * 1000),
        }

        # Best-effort — lineage must never fail processing.
        try:
            db, _ = _get_firebase()
            db.collection(COLLECTION).add(record)
        except Exception as exc:
            log.warning("Lineage write failed", extra={"event": {
                "doc_id": self.doc_id,
                "outcome": outcome,
                "error": str(exc),
            }})

        return outcome
