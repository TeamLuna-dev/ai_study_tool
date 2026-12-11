"""
qdrant_store.py
Stores embedding vectors in Qdrant with per-chunk metadata.

Single responsibility: take embedded chunks and write them to Qdrant.
Does not call OpenAI, parse PDFs, or touch Firebase.

Point IDs are deterministic — uuid5(doc_id:chunk_index) — so replaying
a doc overwrites its own points instead of duplicating them (D2 in
docs/de.phase2.md). This is what makes queue retries (at-least-once
delivery) produce effectively-once vector storage.

Metadata stored per point:
  - user_id      Firebase UID of the uploading user
  - file_name    Original filename as uploaded
  - doc_id       Firestore document ID (links back to the source document)
  - timestamp    ISO-8601 UTC timestamp of when the embedding was stored
  - chunk_index  Position of this chunk in the document (0-based)
  - chunk_type   Element type from unstructured (e.g. NarrativeText, Table)
  - text         The raw chunk text (enables keyword search alongside vector search)
"""

import os
import uuid
from datetime import datetime, timezone
from typing import List

from qdrant_client import QdrantClient
from qdrant_client.models import (
    Distance,
    FieldCondition,
    Filter,
    FilterSelector,
    MatchValue,
    PointStruct,
    VectorParams,
)

from observability.logging_config import get_logger

log = get_logger(__name__)

QDRANT_URL       = os.getenv("QDRANT_URL", "http://localhost:6333")
QDRANT_API_KEY   = os.getenv("QDRANT_API_KEY")
COLLECTION_NAME  = os.getenv("QDRANT_COLLECTION", "study_documents")
VECTOR_SIZE      = 1536  # text-embedding-3-small output dimension


def get_client() -> QdrantClient:
    """Returns a configured Qdrant client."""
    api_key = QDRANT_API_KEY if QDRANT_API_KEY and QDRANT_API_KEY != "paste_your_key_here" else None
    return QdrantClient(url=QDRANT_URL, api_key=api_key)


def ensure_collection(client: QdrantClient) -> None:
    """
    Creates the Qdrant collection if it does not already exist.
    Safe to call on every request — no-op if the collection is already there.
    """
    existing_names = {c.name for c in client.get_collections().collections}
    if COLLECTION_NAME not in existing_names:
        client.create_collection(
            collection_name=COLLECTION_NAME,
            vectors_config=VectorParams(size=VECTOR_SIZE, distance=Distance.COSINE),
        )
        log.info("Created Qdrant collection", extra={"event": {
            "collection": COLLECTION_NAME,
        }})


def store_embeddings(
    chunks: List[dict],
    uid: str,
    file_name: str,
    doc_id: str,
) -> List[str]:
    """
    Upserts embedded chunks into Qdrant.

    Arguments:
        chunks:    List of chunk dicts, each must have "embedding" (from embedder.py)
                   plus "index", "text", and optionally "type".
        uid:       Firebase UID of the uploading user.
        file_name: Original filename (e.g. "lecture_notes.pdf").
        doc_id:    Firestore document ID for this file.

    Returns:
        List of Qdrant point ID strings (UUIDs), one per chunk. Stable
        across reprocessing of the same doc_id — see module docstring.

    Raises:
        qdrant_client.http.exceptions.UnexpectedResponse: If the upsert fails.
    """
    client = get_client()
    ensure_collection(client)

    # Replay safety: delete this doc's existing points before upserting.
    # A re-chunk yielding FEWER chunks would otherwise strand tail
    # vectors under stable IDs; delete+upsert of the same doc stays
    # idempotent either way (D2 in docs/de.phase2.md).
    client.delete(
        collection_name=COLLECTION_NAME,
        points_selector=FilterSelector(
            filter=Filter(must=[FieldCondition(key="doc_id", match=MatchValue(value=doc_id))])
        ),
        wait=True,
    )

    timestamp = datetime.now(timezone.utc).isoformat()
    points: List[PointStruct] = []
    point_ids: List[str] = []

    for chunk in chunks:
        # Deterministic per (doc_id, chunk_index) — NOT uuid4() — so a
        # replay overwrites the same point instead of duplicating it.
        # Identity is chunk["index"], the chunker's stable position
        # (never enumerate() position — a partial replay would renumber).
        point_id = str(uuid.uuid5(uuid.NAMESPACE_URL, f"{doc_id}:{chunk['index']}"))
        point_ids.append(point_id)

        points.append(
            PointStruct(
                id=point_id,
                vector=chunk["embedding"],
                payload={
                    "user_id":     uid,
                    "file_name":   file_name,
                    "doc_id":      doc_id,
                    "timestamp":   timestamp,
                    "chunk_index": chunk["index"],
                    "chunk_type":  chunk.get("type", "text"),
                    "text":        chunk["text"],
                },
            )
        )

    client.upsert(collection_name=COLLECTION_NAME, points=points)
    log.info("Stored vectors in Qdrant", extra={"event": {
        "doc_id": doc_id, "vector_count": len(points),
    }})

    return point_ids
