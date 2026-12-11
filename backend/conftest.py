"""
conftest.py
Root-level pytest fixture setup, loaded before any test module import.

DEV_MODE now defaults to false (safe-by-default, DE-2). features/upload/auth.py
reads it exactly once at first import, and pytest's collection order can import
that module (transitively, via another blueprint) before a test file gets a
chance to set os.environ itself — so a per-file env write can land too late.
Setting it here, in the rootdir conftest that pytest always imports first,
guarantees the dev-mode default is in place before any auth import freezes it.

FIREBASE_STORAGE_BUCKET is required by security/firebase_admin_config.py at
import time, regardless of DEV_MODE — features/progress/routes.py and
services.py import it unconditionally. Any bare-Flask-app test suite that
doesn't go through create_app() (which loads it from .env) needs this set
before collection. Same fix already existed scoped to one test directory
(features/quizgen/tests/conftest.py, from DE-1); centralizing it here covers
every test directory instead of needing a copy in each one.

The autouse guard below (DE-4) is not hygiene — it prevents a measured
hazard. backend/serviceAccountKey.json exists and credentials are valid,
so a Firestore round trip from this venv SUCCEEDS in ~0.26s. An unpatched
seam therefore does not hang or error: it writes junk pipeline_runs docs
into the production project with a green suite, and an unpatched
find_stalled_documents test would run mark_document_error on real user
documents. Suite-wide, not directory-scoped: DE-4's Firestore seams are
exercised from embeddings/tests AND features/upload/tests.
"""

import os
import sys

import pytest

os.environ.setdefault("DEV_MODE", "true")
os.environ.setdefault("FIREBASE_STORAGE_BUCKET", "test-bucket.appspot.com")


@pytest.fixture(autouse=True)
def _no_real_firebase(request, monkeypatch):
    """Fails loudly if a test reaches real Firebase clients."""
    was_initialized = "security.firebase_admin_config" in sys.modules

    # DE-4's own new seam is blocked outright. No pre-existing test calls
    # it, so this cannot move the baseline — and an unpatched lineage
    # write is the worst case in TRAP D: 48 junk pipeline_runs documents
    # in production, each swallowed by finish()'s best-effort try/except.
    # firebase_storage._get_firebase is deliberately NOT blocked here:
    # several pre-existing pipeline tests already call it unpatched
    # (test_pipeline.py's _run_pipeline leaves update_document_status
    # live), so blocking it would change the stated baseline. Flagged as
    # a follow-up in backend/observability/README.md.
    import observability.lineage as lineage_mod

    def _blocked():
        pytest.fail(
            f"{request.node.nodeid} called an unpatched "
            "observability.lineage._get_firebase() — that initializes "
            "security.firebase_admin_config against the real "
            "aitutorproject-197c3 project and writes to pipeline_runs. "
            "Patch observability.lineage._get_firebase instead."
        )

    monkeypatch.setattr(lineage_mod, "_get_firebase", _blocked)

    yield

    if not was_initialized and "security.firebase_admin_config" in sys.modules:
        # Import-time init is expected (blueprints do it at collection);
        # a NEW one mid-test means a live client was just built. This is
        # what fires when a single file or directory is run in isolation
        # — which is exactly how a new test gets written.
        pytest.fail(
            f"{request.node.nodeid} initialized security.firebase_admin_config "
            "during the test — a real Firestore client reached production."
        )
