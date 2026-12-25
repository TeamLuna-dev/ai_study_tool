"""
Ownership checks on PUT /api/ocr/<doc_id>/text.

Uses the real get_document_for_processing against a fake Firestore
client, so a different body or status for a foreign document fails.
"""

from unittest.mock import patch

import pytest

from app import create_app

NOT_FOUND = {"error": "Document not found."}


class FakeSnap:
    def __init__(self, data):
        self.exists = data is not None
        self._data = data

    def to_dict(self):
        return self._data


class FakeDb:
    """Minimal Firestore stand-in: collection().document().get()."""

    def __init__(self, docs):
        self.docs = docs
        self.reads = []

    def collection(self, name):
        assert name == "documents"
        return self

    def document(self, docId):
        self.reads.append(docId)
        self.currentId = docId
        return self

    def get(self):
        return FakeSnap(self.docs.get(self.currentId))


@pytest.fixture
def harness():
    """Client + fake db with store/enqueue/auth patched."""
    db = FakeDb({
        "mine": {"ownerId": "user-1", "status": "pending_review"},
        "theirs": {"ownerId": "user-2", "status": "pending_review"},
        "orphan": {"status": "pending_review"},
    })
    app = create_app()
    app.config["TESTING"] = True
    with patch(
        "features.upload.firebase_storage._get_firebase",
        return_value=(db, None),
    ), patch(
        "features.upload.routes.verify_firebase_token",
        return_value=("user-1", None),
    ) as auth, patch(
        "features.upload.firebase_storage.store_ocr_text"
    ) as store, patch(
        "features.upload.tasks.enqueue_process_document"
    ) as enqueue:
        yield app.test_client(), db, auth, store, enqueue


def put(client, docId, body=None):
    return client.put(
        f"/api/ocr/{docId}/text",
        json={"text": "confirmed"} if body is None else body,
    )


def test_owner_saves_once_and_enqueues_once(harness):
    client, _, _, store, enqueue = harness
    res = put(client, "mine")
    assert res.status_code == 200
    store.assert_called_once_with("mine", "confirmed")
    enqueue.assert_called_once_with("mine", "ocr_confirm")


def test_foreign_document_is_404_and_untouched(harness):
    client, _, _, store, enqueue = harness
    res = put(client, "theirs")
    assert res.status_code == 404
    assert res.get_json() == NOT_FOUND
    store.assert_not_called()
    enqueue.assert_not_called()


def test_missing_document_matches_foreign_document(harness):
    client, _, _, store, enqueue = harness
    missing = put(client, "nope")
    foreign = put(client, "theirs")
    assert missing.status_code == foreign.status_code == 404
    assert missing.get_json() == foreign.get_json() == NOT_FOUND
    assert missing.content_type == foreign.content_type
    store.assert_not_called()
    enqueue.assert_not_called()


def test_document_without_owner_is_404(harness):
    client, _, _, store, enqueue = harness
    res = put(client, "orphan")
    assert res.status_code == 404
    assert res.get_json() == NOT_FOUND
    store.assert_not_called()
    enqueue.assert_not_called()


def test_no_token_is_401_and_reads_nothing(harness):
    client, db, auth, store, enqueue = harness
    auth.return_value = (None, "Missing token")
    res = put(client, "mine")
    assert res.status_code == 401
    assert db.reads == []
    store.assert_not_called()
    enqueue.assert_not_called()


def test_missing_text_field_is_400_and_reads_nothing(harness):
    client, db, _, store, enqueue = harness
    res = put(client, "mine", body={"other": "x"})
    assert res.status_code == 400
    assert db.reads == []
    store.assert_not_called()
    enqueue.assert_not_called()


def test_running_twice_saves_and_enqueues_twice(harness):
    client, _, _, store, enqueue = harness
    assert put(client, "mine").status_code == 200
    assert put(client, "mine").status_code == 200
    assert store.call_count == 2
    assert enqueue.call_count == 2


def test_failed_enqueue_still_returns_502_for_owner(harness):
    client, _, _, store, enqueue = harness
    enqueue.side_effect = RuntimeError("queue down")
    with patch("features.upload.firebase_storage.mark_document_error"):
        res = put(client, "mine")
    assert res.status_code == 502
    store.assert_called_once()
