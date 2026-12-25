"""
test_generate_auth.py
/api/quiz/generate needs a signed-in user, and a doc_id must belong
to that user. Qdrant, the AI and Firestore are all faked.
"""

from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest
from flask import Flask

import features.quizgen.routes as routes
from features.quizgen.routes import quiz_bp
import features.summarizer.firestore as summarizerFirestore
from features.summarizer.firestore import DocumentNotFoundError

# Keep the real lookup; the fakes fixture replaces the route's copy
realLookup = summarizerFirestore.get_document_metadata

VALID_QUIZ = {
    "questions": [
        {"question": "2+2?", "choices": ["3", "4", "5", "6"], "correct_index": 1},
    ]
}
NOT_FOUND_MSG = "Document 'doc-1' not found."


@pytest.fixture
def client():
    app = Flask(__name__)
    app.register_blueprint(quiz_bp, url_prefix="/api/quiz")
    return app.test_client()


@pytest.fixture
def fakes(monkeypatch):
    """Fake every outside call; tests assert on these mocks."""
    chunk = SimpleNamespace(payload={"text": "chunk text", "chunk_index": 0})
    qdrant = MagicMock()
    qdrant.scroll.return_value = ([chunk], None)
    getClient = MagicMock(return_value=qdrant)
    generate = MagicMock()
    ownership = MagicMock(return_value={"ocr_text": "t", "file_name": "f"})

    async def fakeGenerate(notes, question_count=5):
        generate(notes, question_count)
        return VALID_QUIZ

    async def fakeVerify(quiz, notes, client):
        return {"passed": [0], "failed": [], "blocked": False}

    monkeypatch.setattr(routes, "get_client", getClient)
    monkeypatch.setattr(routes, "generate_adaptive_quiz", fakeGenerate)
    monkeypatch.setattr(routes, "get_document_metadata", ownership)
    monkeypatch.setattr(routes, "run_integrity_checks",
                        lambda quiz, notes: {"passed": [0], "failed": [], "blocked": False})
    monkeypatch.setattr(routes, "run_llm_verification", fakeVerify)
    monkeypatch.setattr(routes, "AsyncAnthropic", MagicMock())
    monkeypatch.setattr(routes, "load_dotenv", MagicMock())
    monkeypatch.setattr(routes, "log_integrity_result", MagicMock())
    return SimpleNamespace(qdrant=getClient, ai=generate, ownership=ownership)


def _signedIn(uid="user-abc"):
    return patch("features.quizgen.routes.verify_firebase_token",
                 return_value=(uid, None))


def test_owner_with_doc_id_gets_quiz(client, fakes):
    with _signedIn("user-abc"):
        res = client.post("/api/quiz/generate", json={"doc_id": "doc-1"})

    assert res.status_code == 200
    assert res.json["quiz"] == VALID_QUIZ
    fakes.ownership.assert_called_once_with("doc-1", "user-abc")


def test_signed_in_notes_skip_ownership_check(client, fakes):
    with _signedIn():
        res = client.post("/api/quiz/generate", json={"notes": "some notes"})

    assert res.status_code == 200
    fakes.ownership.assert_not_called()
    fakes.qdrant.assert_not_called()


def test_no_token_is_401_and_nothing_called(client, fakes, monkeypatch):
    import features.upload.auth as auth
    monkeypatch.setattr(auth, "DEV_MODE", False)

    res = client.post("/api/quiz/generate", json={"doc_id": "doc-1"})

    assert res.status_code == 401
    assert "error" in res.json
    fakes.qdrant.assert_not_called()
    fakes.ai.assert_not_called()
    fakes.ownership.assert_not_called()


def test_someone_elses_document_is_404_and_nothing_called(client, fakes):
    fakes.ownership.side_effect = DocumentNotFoundError(NOT_FOUND_MSG)

    with _signedIn("intruder"):
        res = client.post("/api/quiz/generate", json={"doc_id": "doc-1"})

    assert res.status_code == 404
    fakes.qdrant.assert_not_called()
    fakes.ai.assert_not_called()


def _fakeDb(snap):
    db = MagicMock()
    db.collection.return_value.document.return_value.get.return_value = snap
    return db


def test_missing_and_foreign_documents_look_identical(client, fakes, monkeypatch):
    # Use the real ownership lookup so a message difference would show
    monkeypatch.setattr(routes, "get_document_metadata", realLookup)
    missing = SimpleNamespace(exists=False)
    foreign = SimpleNamespace(
        exists=True, to_dict=lambda: {"ownerId": "someone-else"})
    responses = []

    with _signedIn("user-abc"):
        for snap in (missing, foreign):
            monkeypatch.setattr(
                summarizerFirestore, "_get_db", lambda snap=snap: _fakeDb(snap))
            responses.append(
                client.post("/api/quiz/generate", json={"doc_id": "doc-1"}))

    missingRes, foreignRes = responses
    assert missingRes.status_code == foreignRes.status_code == 404
    assert missingRes.get_data() == foreignRes.get_data()
    fakes.qdrant.assert_not_called()
    fakes.ai.assert_not_called()


def test_neither_notes_nor_doc_id_is_400(client, fakes):
    with _signedIn():
        res = client.post("/api/quiz/generate", json={})

    assert res.status_code == 400
    fakes.ownership.assert_not_called()


def test_ownership_checked_on_every_request(client, fakes):
    with _signedIn():
        client.post("/api/quiz/generate", json={"doc_id": "doc-1"})
        client.post("/api/quiz/generate", json={"doc_id": "doc-1"})

    assert fakes.ownership.call_count == 2
