"""
test_jobs.py
DE-6: nightly refresh-user-stats job — OIDC gate, the DQ + row-parity
gate ("fail the publish, keep last good"), mart rebuild, and
reverse-ETL to Firestore user_stats/{uid} with stale-doc cleanup.
"""

import json
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest
from flask import Flask

import features.progress.jobs as jobs_mod
from features.progress.jobs import jobs_bp


@pytest.fixture
def app():
    app = Flask(__name__)
    app.register_blueprint(jobs_bp, url_prefix="/internal/jobs")
    return app


@pytest.fixture
def client(app):
    return app.test_client()


def _bq_result(rows):
    """A client.query(...) stand-in whose .result() yields `rows`."""
    query_result = MagicMock()
    query_result.result.return_value = rows
    return query_result


def _configure_firestore(mock_db, firestore_count, existing_user_stats_ids=()):
    """
    Wires collection("quiz_attempts") for the parity count() read and
    collection("user_stats") for document()/list_documents()/batch —
    routed by collection name, since a bare MagicMock returns the same
    child object regardless of call args.
    """
    quiz_attempts_coll = MagicMock()
    quiz_attempts_coll.count.return_value.get.return_value = [
        [SimpleNamespace(value=firestore_count)]
    ]

    user_stats_coll = MagicMock()
    user_stats_coll.list_documents.return_value = [
        SimpleNamespace(id=uid) for uid in existing_user_stats_ids
    ]
    user_stats_coll.document.side_effect = lambda uid: SimpleNamespace(id=uid)

    collections = {"quiz_attempts": quiz_attempts_coll, "user_stats": user_stats_coll}
    mock_db.collection.side_effect = lambda name: collections[name]

    mock_batch = MagicMock()
    mock_db.batch.return_value = mock_batch
    return mock_batch


def _one_json_line(capsys):
    lines = [l for l in capsys.readouterr().out.splitlines() if l.strip()]
    assert len(lines) == 1, f"expected exactly one log line, got {lines}"
    return json.loads(lines[0])


# ═══════════════════════════════════════════════════════════════════════════
# (a) OIDC gate — verified before anything else, same shape as
# features/upload/tests/test_tasks.py. DEV_MODE defaults true via
# conftest.py, so these force it False to exercise the real check.
# ═══════════════════════════════════════════════════════════════════════════

def test_missing_bearer_token_rejected(client, monkeypatch):
    monkeypatch.setattr(jobs_mod, "DEV_MODE", False)
    res = client.post("/internal/jobs/refresh-user-stats")
    assert res.status_code == 403


def test_invalid_oidc_token_rejected(client, monkeypatch):
    monkeypatch.setattr(jobs_mod, "DEV_MODE", False)
    with patch.object(
        jobs_mod.google_id_token, "verify_oauth2_token",
        side_effect=ValueError("bad token"),
    ):
        res = client.post(
            "/internal/jobs/refresh-user-stats",
            headers={"Authorization": "Bearer faketoken"},
        )
    assert res.status_code == 403


def test_wrong_service_account_rejected(client, monkeypatch):
    monkeypatch.setattr(jobs_mod, "DEV_MODE", False)
    with patch.object(
        jobs_mod.google_id_token, "verify_oauth2_token",
        return_value={"email": "someone-else@example.com", "email_verified": True},
    ):
        res = client.post(
            "/internal/jobs/refresh-user-stats",
            headers={"Authorization": "Bearer faketoken"},
        )
    assert res.status_code == 403


# ═══════════════════════════════════════════════════════════════════════════
# (b) DQ failure aborts before the parity check even runs — TRAP B:
# bigquery is lazy-imported, so patch google.cloud.bigquery.Client,
# not features.progress.jobs.bigquery (that name doesn't exist between
# calls).
# ═══════════════════════════════════════════════════════════════════════════

@patch("features.progress.jobs.db")
@patch("google.cloud.bigquery.Client")
def test_dq_failure_aborts_before_mart(mock_client_cls, mock_db, client, capsys):
    mock_client = MagicMock()
    mock_client_cls.return_value = mock_client
    mock_client.query.return_value = _bq_result([
        SimpleNamespace(assertion="null_keys", failing_rows=0),
        SimpleNamespace(assertion="percentage_bounds", failing_rows=2),
        SimpleNamespace(assertion="duplicate_attempt_ids", failing_rows=0),
    ])

    res = client.post("/internal/jobs/refresh-user-stats")

    assert res.status_code == 500
    # Short-circuited: the parity query and the mart rebuild never ran.
    assert mock_client.query.call_count == 1
    mock_db.collection.assert_not_called()
    mock_db.batch.assert_not_called()

    payload = _one_json_line(capsys)
    assert payload["event_type"] == "user_stats_refresh_failed"
    assert payload["severity"] == "ERROR"
    assert payload["failed_assertions"] == {"percentage_bounds": 2}


# ═══════════════════════════════════════════════════════════════════════════
# (c) parity failure aborts — same guarantees as (b)
# ═══════════════════════════════════════════════════════════════════════════

@patch("features.progress.jobs.db")
@patch("google.cloud.bigquery.Client")
def test_parity_failure_aborts_before_mart(mock_client_cls, mock_db, client, capsys):
    mock_client = MagicMock()
    mock_client_cls.return_value = mock_client
    _configure_firestore(mock_db, firestore_count=5)

    mock_client.query.side_effect = [
        _bq_result([SimpleNamespace(assertion="null_keys", failing_rows=0)]),
        _bq_result([SimpleNamespace(staging_rows=4)]),
    ]

    res = client.post("/internal/jobs/refresh-user-stats")

    assert res.status_code == 500
    # Assertions + parity ran; the mart-rebuild query never fired.
    assert mock_client.query.call_count == 2
    mock_db.batch.assert_not_called()

    payload = _one_json_line(capsys)
    assert payload["event_type"] == "user_stats_refresh_failed"
    assert payload["failed_assertions"] == {"row_parity": 1}  # 5 - 4


# ═══════════════════════════════════════════════════════════════════════════
# (d) success: mart rebuild + reverse-ETL + stale-doc cleanup
# ═══════════════════════════════════════════════════════════════════════════

@patch("features.progress.jobs.db")
@patch("google.cloud.bigquery.Client")
def test_success_writes_user_stats_and_deletes_stale(mock_client_cls, mock_db, client):
    mock_client = MagicMock()
    mock_client_cls.return_value = mock_client
    mock_batch = _configure_firestore(
        mock_db, firestore_count=3, existing_user_stats_ids=["user-a", "user-stale"]
    )

    mock_client.query.side_effect = [
        _bq_result([SimpleNamespace(assertion="null_keys", failing_rows=0)]),
        _bq_result([SimpleNamespace(staging_rows=3)]),
        _bq_result([]),  # mart rebuild — .result() return value unused
        _bq_result([
            SimpleNamespace(user_id="user-a", topic="Math", attempts=2,
                             avg_pct=80.0, is_weak=False),
            SimpleNamespace(user_id="user-a", topic="Bio", attempts=1,
                             avg_pct=50.0, is_weak=True),
            SimpleNamespace(user_id="user-b", topic="Math", attempts=1,
                             avg_pct=90.0, is_weak=False),
        ]),
    ]

    res = client.post("/internal/jobs/refresh-user-stats")

    assert res.status_code == 200
    assert res.json == {"users_updated": 2, "stale_stats_deleted": 1, "mart_rows": 3}

    # user-a and user-b get a full-replace set(); user-stale (present in
    # the Firestore mock, absent from this run's mart) gets deleted.
    set_by_uid = {c.args[0].id: c.args[1] for c in mock_batch.set.call_args_list}
    assert set(set_by_uid) == {"user-a", "user-b"}
    assert set_by_uid["user-a"]["topics"] == [
        {"topic": "Math", "average_score": 80.0, "is_weak": False},
        {"topic": "Bio", "average_score": 50.0, "is_weak": True},
    ]
    assert set_by_uid["user-b"]["topics"] == [
        {"topic": "Math", "average_score": 90.0, "is_weak": False},
    ]
    assert set_by_uid["user-a"]["source"] == "mart.user_topic_performance"

    assert mock_batch.delete.call_count == 1
    assert mock_batch.delete.call_args.args[0].id == "user-stale"
