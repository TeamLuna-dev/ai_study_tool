"""
test_firebase_storage_privacy.py
DE-2: uploaded files must stay private — no make_public() call, no
storageUrl written to Firestore, no storage_url in the returned dict.

Imports firebase_storage.py directly rather than going through main.py,
whose broken relative import (see TRAP C in de.phase3.md) prevents
test_firebase_storage.py from being collected at all. firebase_storage's
_get_firebase() is lazily imported specifically so this module can be
tested without real Firebase credentials — patch that, not the module.
"""

import json
import os
import sys
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

# Backend dir must be on sys.path — this tests/ package has no __init__.py,
# so pytest won't insert it for us the way it does for sibling packages.
sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "..", ".."))

from features.upload import firebase_storage


def _mock_firebase(mock_get_firebase, doc_id="doc-abc123"):
    """Wires a mock (db, bucket) pair with a working blob + add()."""
    mock_db = MagicMock()
    mock_bucket = MagicMock()
    mock_get_firebase.return_value = (mock_db, mock_bucket)

    mock_bucket.blob.return_value = MagicMock()

    mock_doc_ref = MagicMock()
    mock_doc_ref.id = doc_id
    mock_db.collection.return_value.add.return_value = (None, mock_doc_ref)

    return mock_db, mock_bucket


@patch("features.upload.firebase_storage._get_firebase")
def test_upload_never_calls_make_public(mock_get_firebase):
    _, mock_bucket = _mock_firebase(mock_get_firebase)

    firebase_storage.upload_file_to_storage(
        file_bytes=b"hello",
        uid="user-1",
        original_filename="notes.pdf",
        mimetype="application/pdf",
    )

    mock_bucket.blob.return_value.make_public.assert_not_called()


@patch("features.upload.firebase_storage._get_firebase")
def test_firestore_payload_has_no_storage_url(mock_get_firebase):
    mock_db, _ = _mock_firebase(mock_get_firebase)

    firebase_storage.upload_file_to_storage(
        file_bytes=b"hello",
        uid="user-1",
        original_filename="notes.pdf",
        mimetype="application/pdf",
    )

    written_payload = mock_db.collection.return_value.add.call_args.args[0]
    assert "storageUrl" not in written_payload
    assert written_payload["storagePath"].startswith("users/user-1/documents/")


@patch("features.upload.firebase_storage._get_firebase")
def test_result_dict_has_no_storage_url(mock_get_firebase):
    _mock_firebase(mock_get_firebase, doc_id="doc-abc123")

    result = firebase_storage.upload_file_to_storage(
        file_bytes=b"hello",
        uid="user-1",
        original_filename="notes.pdf",
        mimetype="application/pdf",
    )

    assert "storage_url" not in result
    assert result["doc_id"] == "doc-abc123"
    assert result["storage_path"].startswith("users/user-1/documents/")


# ═══════════════════════════════════════════════════════════════════════════
# DE-4 (a) mark_document_error is the single document_processing_failed
# emitter, and it emits BEFORE the write — so the metric counts the
# failure even when Firestore is what is failing.
# ═══════════════════════════════════════════════════════════════════════════

def _events(capsys) -> list:
    return [json.loads(l) for l in capsys.readouterr().out.splitlines() if l.strip()]


@patch("features.upload.firebase_storage._get_firebase")
def test_mark_error_emits_failure_event(mock_get_firebase, capsys):
    mock_get_firebase.return_value = (MagicMock(), MagicMock())

    firebase_storage.mark_document_error("doc-1", "quality", "dim mismatch")

    event = next(
        e for e in _events(capsys)
        if e.get("event_type") == "document_processing_failed"
    )
    assert event["severity"] == "ERROR"
    assert event["doc_id"] == "doc-1"
    assert event["stage"] == "quality"
    assert event["error"] == "dim mismatch"


@patch("features.upload.firebase_storage._get_firebase")
def test_mark_error_emits_even_when_the_write_raises(mock_get_firebase, capsys):
    mock_db = MagicMock()
    mock_db.collection.return_value.document.return_value.update.side_effect = (
        RuntimeError("Firestore down")
    )
    mock_get_firebase.return_value = (mock_db, MagicMock())

    firebase_storage.mark_document_error("doc-1", "storage", "Qdrant refused")

    events = _events(capsys)
    assert any(e.get("event_type") == "document_processing_failed" for e in events)
    # And the swallowed write is its own WARNING, not a second failure event.
    assert any(e["severity"] == "WARNING" for e in events)


@patch("features.upload.firebase_storage._get_firebase")
def test_mark_error_stamps_status_updated_at(mock_get_firebase):
    mock_db = MagicMock()
    mock_get_firebase.return_value = (mock_db, MagicMock())

    firebase_storage.mark_document_error("doc-1", "task", "enqueue failed")

    written = mock_db.collection.return_value.document.return_value.update.call_args.args[0]
    assert "statusUpdatedAt" in written
    assert written["status"] == "error"


# ═══════════════════════════════════════════════════════════════════════════
# DE-4 (b) statusUpdatedAt on every status write — the SLO's clock
# ═══════════════════════════════════════════════════════════════════════════

@patch("features.upload.firebase_storage._get_firebase")
def test_update_status_stamps_status_updated_at(mock_get_firebase):
    mock_db = MagicMock()
    mock_get_firebase.return_value = (mock_db, MagicMock())

    firebase_storage.update_document_status("doc-1", "embedding")

    written = mock_db.collection.return_value.document.return_value.update.call_args.args[0]
    assert written["status"] == "embedding"
    assert "statusUpdatedAt" in written


@patch("features.upload.firebase_storage._get_firebase")
def test_extra_cannot_clobber_status_updated_at(mock_get_firebase):
    """The stamp is applied AFTER the extra merge, on purpose."""
    mock_db = MagicMock()
    mock_get_firebase.return_value = (mock_db, MagicMock())

    firebase_storage.update_document_status(
        "doc-1", "ready", {"statusUpdatedAt": "hijacked", "vectorIds": ["v1"]},
    )

    written = mock_db.collection.return_value.document.return_value.update.call_args.args[0]
    assert written["statusUpdatedAt"] != "hijacked"
    assert written["vectorIds"] == ["v1"]


# ═══════════════════════════════════════════════════════════════════════════
# DE-4 (c) find_stalled_documents — the reconciler's query
# ═══════════════════════════════════════════════════════════════════════════

def _snapshot(doc_id, status, status_updated_at=None, uploaded_at=None):
    record = {"status": status, "fileName": f"{doc_id}.pdf", "ownerId": "u1"}
    if status_updated_at is not None:
        record["statusUpdatedAt"] = status_updated_at
    if uploaded_at is not None:
        record["uploadedAt"] = uploaded_at
    return SimpleNamespace(id=doc_id, to_dict=lambda: record)


def _stalled_with(mock_get_firebase, snapshots, threshold_minutes=30):
    mock_db = MagicMock()
    mock_get_firebase.return_value = (mock_db, MagicMock())

    query = mock_db.collection.return_value.where.return_value.limit.return_value
    query.stream.return_value = snapshots

    result = firebase_storage.find_stalled_documents(threshold_minutes)
    return result, mock_db


@patch("features.upload.firebase_storage._get_firebase")
def test_fresh_document_is_not_stalled(mock_get_firebase):
    fresh = datetime.now(timezone.utc) - timedelta(minutes=2)
    stalled, _ = _stalled_with(
        mock_get_firebase, [_snapshot("d1", "embedding", status_updated_at=fresh)],
    )
    assert stalled == []


@patch("features.upload.firebase_storage._get_firebase")
def test_old_status_updated_at_is_stalled(mock_get_firebase):
    old = datetime.now(timezone.utc) - timedelta(hours=2)
    stalled, _ = _stalled_with(
        mock_get_firebase, [_snapshot("d1", "extracting", status_updated_at=old)],
    )
    assert [r["doc_id"] for r in stalled] == ["d1"]
    assert stalled[0]["status"] == "extracting"
    assert stalled[0]["file_name"] == "d1.pdf"


@patch("features.upload.firebase_storage._get_firebase")
def test_legacy_document_falls_back_to_uploaded_at(mock_get_firebase):
    """Pre-DE-4 docs have no statusUpdatedAt."""
    old = datetime.now(timezone.utc) - timedelta(days=3)
    fresh = datetime.now(timezone.utc) - timedelta(minutes=1)

    stalled, _ = _stalled_with(mock_get_firebase, [
        _snapshot("old", "storing", uploaded_at=old),
        _snapshot("new", "storing", uploaded_at=fresh),
    ])
    assert [r["doc_id"] for r in stalled] == ["old"]


@patch("features.upload.firebase_storage._get_firebase")
def test_document_with_no_timestamp_is_stalled(mock_get_firebase):
    stalled, _ = _stalled_with(mock_get_firebase, [_snapshot("d1", "processing")])
    assert [r["doc_id"] for r in stalled] == ["d1"]


@patch("features.upload.firebase_storage._get_firebase")
def test_pending_review_is_never_queried(mock_get_firebase):
    """It waits on a human — terminal for SLO purposes."""
    _, mock_db = _stalled_with(mock_get_firebase, [])

    field, operator, values = mock_db.collection.return_value.where.call_args.args
    assert field == "status"
    assert operator == "in"
    assert "pending_review" not in values
    assert set(values) == {"processing", "extracting", "embedding", "storing"}


@patch("features.upload.firebase_storage._get_firebase")
def test_query_is_bounded(mock_get_firebase):
    """An unbounded stream over a growing collection is the one risk here."""
    _, mock_db = _stalled_with(mock_get_firebase, [])
    mock_db.collection.return_value.where.return_value.limit.assert_called_once_with(200)
