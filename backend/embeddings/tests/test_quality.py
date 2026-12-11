"""
test_quality.py
DE-4 / D7: the in-pipeline DQ gate. Pure unit tests — no Firestore,
no Qdrant, no pipeline.

Every violation class in D7's list gets its own case; a gate that
silently stops checking one of them is the failure mode that matters.
"""

import math
import os
import sys

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..")))

from embeddings.quality import validate_chunks
from embeddings.qdrant_store import VECTOR_SIZE
from processing.processing.chunker import MAX_CHARACTERS


def _chunk(text="hello", embedding=None):
    chunk = {"index": 0, "text": text, "type": "text"}
    if embedding is not None:
        chunk["embedding"] = embedding
    return chunk


# ═══════════════════════════════════════════════════════════════════════════
# happy path
# ═══════════════════════════════════════════════════════════════════════════

def test_valid_chunks_pass():
    chunks = [_chunk(embedding=[0.1] * VECTOR_SIZE) for _ in range(3)]
    assert validate_chunks(chunks) == []


# ═══════════════════════════════════════════════════════════════════════════
# each violation class
# ═══════════════════════════════════════════════════════════════════════════

def test_empty_chunk_list_is_a_violation():
    violations = validate_chunks([])
    assert len(violations) == 1
    assert "chunk_count" in violations[0]


def test_blank_text_is_a_violation():
    violations = validate_chunks([_chunk(text="   ", embedding=[0.1] * VECTOR_SIZE)])
    assert any("empty or blank" in v for v in violations)
    assert "chunk 0" in violations[0]


def test_oversize_text_is_a_violation():
    long_text = "x" * (MAX_CHARACTERS + 1)
    violations = validate_chunks([_chunk(text=long_text, embedding=[0.1] * VECTOR_SIZE)])
    assert any("ceiling" in v for v in violations)


def test_missing_embedding_is_a_violation():
    violations = validate_chunks([_chunk()])
    assert any("no embedding" in v for v in violations)


def test_wrong_dimension_is_a_violation():
    violations = validate_chunks([_chunk(embedding=[0.1] * 768)])
    assert any("768 dimensions" in v for v in violations)


def test_nan_is_a_violation():
    embedding = [0.1] * VECTOR_SIZE
    embedding[5] = math.nan
    violations = validate_chunks([_chunk(embedding=embedding)])
    assert any("NaN" in v for v in violations)


def test_all_zero_vector_is_a_violation():
    violations = validate_chunks([_chunk(embedding=[0.0] * VECTOR_SIZE)])
    assert any("all zeros" in v for v in violations)


# ═══════════════════════════════════════════════════════════════════════════
# the violation index is what makes a failure diagnosable
# ═══════════════════════════════════════════════════════════════════════════

def test_violations_name_the_offending_chunk_index():
    chunks = [
        _chunk(embedding=[0.1] * VECTOR_SIZE),
        _chunk(embedding=[0.0] * VECTOR_SIZE),
    ]
    violations = validate_chunks(chunks)
    assert len(violations) == 1
    assert violations[0].startswith("chunk 1")


def test_ceilings_are_imported_not_redeclared():
    """A re-declared ceiling can silently disagree with the chunker."""
    import embeddings.quality as quality

    assert quality.VECTOR_SIZE is VECTOR_SIZE
    assert quality.MAX_CHARACTERS == MAX_CHARACTERS
