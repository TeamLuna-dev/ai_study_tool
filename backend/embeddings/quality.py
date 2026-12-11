"""
quality.py
In-pipeline data-quality gate, run between embed and store
(DE-4 / D7 in docs/de.phase2.md).

Nothing reaches Qdrant without passing this. A violation becomes
mark_document_error(stage="quality") — the same error state machine
users already see, rather than a new failure vocabulary.

The ceilings are imported, never re-declared, so the gate can never
silently disagree with the code that produced the data.
"""

import math

from processing.processing.chunker import MAX_CHARACTERS
from embeddings.qdrant_store import VECTOR_SIZE


def validate_chunks(chunks) -> list:
    """
    Returns a list of human-readable violations; an empty list passes.

    Checks (D7's list, complete): chunk_count > 0, non-blank text,
    len(text) <= MAX_CHARACTERS, an "embedding" of exactly VECTOR_SIZE
    floats, no NaN, and no all-zero vector.

    MAX_CHARACTERS is the Unstructured structural ceiling (chunker.py:136);
    chunk_text/_character_chunk use DEFAULT_CHUNK_SIZE=500. 500 < 1500, so
    the gate is correct today — but setting CHUNK_MAX_CHARACTERS below 500
    would fail every OCR-confirmed doc while the chunker behaves as designed.
    """
    violations = []

    # `not chunks`, not len()==0: a bare MagicMock has len 0 but is truthy.
    if not chunks:
        return ["chunk_count is 0 — nothing to store"]

    for index, chunk in enumerate(chunks):
        text = (chunk.get("text") or "") if isinstance(chunk, dict) else ""
        if not text.strip():
            violations.append(f"chunk {index}: text is empty or blank")
        elif len(text) > MAX_CHARACTERS:
            violations.append(
                f"chunk {index}: text is {len(text)} chars, over the "
                f"{MAX_CHARACTERS}-char ceiling"
            )

        embedding = chunk.get("embedding") if isinstance(chunk, dict) else None
        if embedding is None:
            violations.append(f"chunk {index}: no embedding")
            continue

        if len(embedding) != VECTOR_SIZE:
            violations.append(
                f"chunk {index}: embedding has {len(embedding)} dimensions, "
                f"expected {VECTOR_SIZE}"
            )
            continue

        if any(isinstance(v, float) and math.isnan(v) for v in embedding):
            violations.append(f"chunk {index}: embedding contains NaN")
            continue

        if not any(embedding):
            violations.append(f"chunk {index}: embedding is all zeros")

    return violations
