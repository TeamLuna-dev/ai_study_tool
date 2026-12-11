"""
test_lineage.py
DE-4: PipelineRun in isolation — stage timing, the pipeline_runs field
table (DE-7's read contract), and the best-effort write.

Patches the lazy firebase getter, firebase_storage-style. NOTE these
tests do NOT prove AC1: they exercise the class, not pipeline.py's use
of it. The AC1 check is test_pipeline_errors.py's REAL-PipelineRun test.
"""

import json
import os
import sys
from datetime import datetime, timezone
from unittest.mock import MagicMock, patch

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..")))

from observability.lineage import PipelineRun


def _written_record(mock_get_firebase) -> dict:
    mock_db = mock_get_firebase.return_value[0]
    return mock_db.collection.return_value.add.call_args.args[0]


def _mock_firebase(mock_get_firebase):
    mock_db = MagicMock()
    mock_get_firebase.return_value = (mock_db, MagicMock())
    return mock_db


# ═══════════════════════════════════════════════════════════════════════════
# (e) stage timing + the field table
# ═══════════════════════════════════════════════════════════════════════════

@patch("observability.lineage._get_firebase")
def test_stage_records_ms_and_emits_all_four_fields(mock_get_firebase, capsys):
    _mock_firebase(mock_get_firebase)
    run = PipelineRun("doc-1", "notes.pdf", "upload", attempt=2)

    with run.stage("extracting"):
        pass

    assert isinstance(run.stages["extracting"], int)
    assert run.stages["extracting"] >= 0

    line = json.loads(capsys.readouterr().out.strip().splitlines()[-1])
    assert line["event_type"] == "pipeline_stage_completed"
    assert line["doc_id"] == "doc-1"
    assert line["stage"] == "extracting"
    assert line["attempt"] == 2
    assert isinstance(line["duration_ms"], int)
    assert line["severity"] == "INFO"


@patch("observability.lineage._get_firebase")
def test_stage_timing_survives_an_exception(mock_get_firebase):
    """try/finally — the SLO cares most about the runs that died."""
    _mock_firebase(mock_get_firebase)
    run = PipelineRun("doc-1", "notes.pdf", "upload")

    try:
        with run.stage("extracting"):
            raise RuntimeError("boom")
    except RuntimeError:
        pass

    assert "extracting" in run.stages


@patch("observability.lineage._get_firebase")
def test_finish_writes_one_record_with_the_field_table(mock_get_firebase):
    mock_db = _mock_firebase(mock_get_firebase)
    run = PipelineRun("doc-1", "notes.pdf", "upload", attempt=1)

    with run.stage("extracting"):
        pass
    with run.stage("embedding"):
        pass

    returned = run.finish("ready", chunk_count=7, vector_count=7)

    assert returned == "ready"
    mock_db.collection.assert_called_with("pipeline_runs")
    assert mock_db.collection.return_value.add.call_count == 1

    record = _written_record(mock_get_firebase)
    assert record["docId"] == "doc-1"
    assert record["fileName"] == "notes.pdf"
    assert record["trigger"] == "upload"
    assert record["attempt"] == 1
    assert record["outcome"] == "ready"
    assert set(record["stages"]) == {"extracting", "embedding"}
    assert record["chunkCount"] == 7
    assert record["vectorCount"] == 7
    assert record["errorStage"] is None
    assert record["errorMessage"] is None
    assert isinstance(record["durationMs"], int)
    assert record["durationMs"] >= sum(record["stages"].values())


@patch("observability.lineage._get_firebase")
def test_started_at_is_timezone_aware(mock_get_firebase):
    """Naive datetimes write fine but raise on every read-back (TRAP F)."""
    _mock_firebase(mock_get_firebase)
    run = PipelineRun("doc-1", "notes.pdf", "upload")
    run.finish("ready")

    started_at = _written_record(mock_get_firebase)["startedAt"]
    assert started_at.tzinfo is not None
    # The comparison a naive value would make raise.
    assert started_at <= datetime.now(timezone.utc)


@patch("observability.lineage._get_firebase")
def test_error_outcome_carries_stage_and_message(mock_get_firebase):
    _mock_firebase(mock_get_firebase)
    run = PipelineRun("doc-1", "notes.pdf", "ocr_confirm")

    outcome = run.finish(
        "error", error_stage="quality", error_message="dim mismatch",
    )

    assert outcome == "error"
    record = _written_record(mock_get_firebase)
    assert record["errorStage"] == "quality"
    assert record["errorMessage"] == "dim mismatch"


@patch("observability.lineage._get_firebase")
def test_log_injects_doc_id_trigger_attempt_and_open_stage(mock_get_firebase, capsys):
    _mock_firebase(mock_get_firebase)
    run = PipelineRun("doc-1", "notes.pdf", "upload", attempt=3)

    with run.stage("embedding"):
        run.log("INFO", "Embedding chunks", chunks=4)

    lines = [json.loads(l) for l in capsys.readouterr().out.strip().splitlines()]
    emitted = next(l for l in lines if l["message"] == "Embedding chunks")
    assert emitted["doc_id"] == "doc-1"
    assert emitted["trigger"] == "upload"
    assert emitted["attempt"] == 3
    assert emitted["stage"] == "embedding"
    assert emitted["chunks"] == 4


# ═══════════════════════════════════════════════════════════════════════════
# (f) the write is best-effort — lineage must never fail processing
# ═══════════════════════════════════════════════════════════════════════════

@patch("observability.lineage._get_firebase")
def test_firestore_failure_is_swallowed_and_logged(mock_get_firebase, capsys):
    mock_db = _mock_firebase(mock_get_firebase)
    mock_db.collection.return_value.add.side_effect = RuntimeError("Firestore down")

    run = PipelineRun("doc-1", "notes.pdf", "upload")
    outcome = run.finish("ready")

    assert outcome == "ready"
    line = json.loads(capsys.readouterr().out.strip().splitlines()[-1])
    assert line["severity"] == "WARNING"
    assert line["doc_id"] == "doc-1"
    assert "Firestore down" in line["error"]
