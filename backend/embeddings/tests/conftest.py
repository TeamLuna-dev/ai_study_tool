"""
conftest.py (embeddings/tests)
Neutralizes DE-4's two new pipeline seams for the existing pipeline tests.

monkeypatch, never bare assignment: 33 of the tests in this directory
already leak un-restored `pipeline.X = MagicMock()` assignments, so an
unrestored fixture would accumulate call counts across tests and make
assertions order-dependent.

raising=False because these names are patched, not required — and the
import stays inside the fixture body: this directory also collects
test_embedder.py and test_qdrant_store.py, which import neither pipeline
nor its sys.path setup.

Tests that need the real objects (the AC1 lineage test) override this
with their own monkeypatch.setattr — the last setattr wins.
"""

import os
import sys
from unittest.mock import MagicMock

import pytest

# Same insert the pipeline test files do — `pipeline` is imported bare.
sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))


@pytest.fixture(autouse=True)
def _stub_pipeline_observability(monkeypatch):
    import pipeline

    monkeypatch.setattr(pipeline, "PipelineRun", MagicMock(), raising=False)
    monkeypatch.setattr(pipeline, "validate_chunks", lambda chunks: [], raising=False)
