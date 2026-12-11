"""
firebase_storage.py

Handles only Firebase Storage uploads and Firestore document management.
Does not validate files, generate embeddings, or handle HTTP concerns.

Imports firebase_admin_config lazily (inside functions, not at module level)
so this file can be imported in tests without needing real Firebase credentials.

Every status write stamps statusUpdatedAt, which is what makes both the
ingestion SLO and the stuck-doc reconciler measurable. mark_document_error
is the single chokepoint that emits document_processing_failed — it already
sees every document failure (pipeline stages, queue/infra, the quality gate
and the reconciler), so one emitter covers all four populations.
"""

import os
import uuid
from datetime import datetime, timedelta, timezone

from google.cloud.firestore_v1 import SERVER_TIMESTAMP

from observability.logging_config import get_logger

log = get_logger(__name__)

# Statuses the pipeline passes through but never rests in. Declared HERE,
# not in tasks.py: tasks.py already imports downward from this module, so
# the reverse import would close a cycle and break app boot.
# pending_review is deliberately absent — it waits on a human, which makes
# it terminal for SLO purposes even though processing later resumes.
NON_TERMINAL_STATUSES = ("processing", "extracting", "embedding", "storing")


class FirebaseStorageError(Exception):
    """
    Raised when a Firebase Storage upload or Firestore write fails.
    Callers catch this to return a meaningful error response to the frontend.
    """


def _get_firebase():
    """
    Lazily imports Firebase clients so this module can be imported in tests
    without triggering a real Firebase connection.

    Returns:
        (db, bucket) tuple from firebase_admin_config.
    """
    import sys
    # Resolves to backend/features, not backend/ — the import below works
    # because backend/ is already on sys.path. Left as-is deliberately.
    backend_dir = os.path.join(os.path.dirname(__file__), "..")
    if os.path.abspath(backend_dir) not in sys.path:
        sys.path.insert(0, os.path.abspath(backend_dir))

    from security.firebase_admin_config import db, bucket
    return db, bucket


def upload_file_to_storage(
    file_bytes: bytes,
    uid: str,
    original_filename: str,
    mimetype: str,
) -> dict:
    """
    Uploads a file to Firebase Storage and creates a Firestore document.

    Storage path: users/{uid}/documents/{uuid}_{original_filename}

    Arguments:
        file_bytes:        Raw bytes of the uploaded file.
        uid:               Firebase UID of the authenticated user.
        original_filename: Original filename as uploaded by the student.
        mimetype:          MIME type e.g. "application/pdf".

    Returns:
        dict with doc_id, storage_path.

    Raises:
        FirebaseStorageError: If the Storage upload or Firestore write fails.
    """
    db, bucket = _get_firebase()

    unique_filename = f"{uuid.uuid4().hex}_{original_filename}"
    storage_path    = f"users/{uid}/documents/{unique_filename}"

    # ── Step 1: Upload to Firebase Storage ───────────────────────────────
    # No make_public() — objects stay private; storage.rules is the ACL now.
    try:
        blob = bucket.blob(storage_path)
        blob.upload_from_string(file_bytes, content_type=mimetype)

    except Exception as exc:
        raise FirebaseStorageError(
            f"Failed to upload file to Storage: {exc}"
        ) from exc

    # ── Step 2: Create Firestore document ─────────────────────────────────
    try:
        _, doc_ref = db.collection("documents").add({
            "ownerId":     uid,
            "fileName":    original_filename,
            "fileType":    mimetype.split("/")[-1],
            "fileSize":    len(file_bytes),
            "storagePath": storage_path,
            # Full MIME, so the task handler can replay without re-reading
            # blob.content_type; additive, pre-DE-3 docs fall back to it.
            "mimeType":    mimetype,
            "uploadedAt":  SERVER_TIMESTAMP,
            "status":      "processing",
            "vectorIds":   [],
            "roomId":      None,
        })

    except Exception as exc:
        raise FirebaseStorageError(
            f"Failed to create Firestore document: {exc}"
        ) from exc

    log.info("File uploaded", extra={"event": {
        "doc_id": doc_ref.id,
        "file_name": original_filename,
        "storage_path": storage_path,
    }})

    return {
        "doc_id":       doc_ref.id,
        "storage_path": storage_path,
    }



def update_document_status(doc_id: str, status: str, extra: dict = None) -> None:
    """
    Sets the Firestore document's status field.
    Used by the pipeline to broadcast each processing stage to the frontend.

    Arguments:
        doc_id:  Firestore document ID.
        status:  One of "processing", "extracting", "embedding",
                 "pending_review", "storing", "ready", "error".
        extra:   Optional extra fields to merge into the update (e.g. vectorIds).
    """
    db, _ = _get_firebase()
    update = {"status": status}
    if extra:
        update.update(extra)
    # After the merge, so a caller's extra can never clobber the stamp
    # the SLO and the reconciler both read.
    update["statusUpdatedAt"] = SERVER_TIMESTAMP
    try:
        db.collection("documents").document(doc_id).update(update)
    except Exception as exc:
        # Non-fatal — log but don't crash the pipeline
        log.warning("Could not update document status", extra={"event": {
            "doc_id": doc_id, "status": status, "error": str(exc),
        }})



def mark_document_ready(doc_id: str, vector_ids: list) -> None:
    """
    Updates a Firestore document status to "ready" after embeddings stored.
    """
    update_document_status(doc_id, "ready", {"vectorIds": vector_ids})
    log.info("Document marked ready", extra={"event": {
        "doc_id": doc_id, "vector_count": len(vector_ids),
    }})


def get_document_for_processing(doc_id: str) -> dict | None:
    """
    Fetches everything the task handler needs to (re)process a document.
    None means the doc was deleted between enqueue and delivery — the
    handler acks that instead of retrying.

    Exceptions propagate (unlike the other read helpers here): the task
    handler's retry logic depends on Firestore failures surfacing as
    real errors, not silently degrading to an empty result.
    """
    db, _ = _get_firebase()
    snap = db.collection("documents").document(doc_id).get()
    if not snap.exists:
        return None
    data = snap.to_dict()
    return {
        "owner_id":    data.get("ownerId"),
        "file_name":   data.get("fileName"),
        "storage_path": data.get("storagePath"),
        "mime_type":   data.get("mimeType"),
        "ocr_text":    data.get("ocr_text", ""),
        "status":      data.get("status"),
    }


def download_document(storage_path: str) -> tuple[bytes, str | None]:
    """
    Re-downloads raw bytes from Storage for replay — this is what turns
    "bytes retained" (the raw layer already existed) into "pipeline
    replayable" (D2 in docs/de.phase2.md).

    Returns (file_bytes, content_type). content_type is only populated
    after blob.reload() — bucket.blob() alone builds a metadata-less stub.

    Exceptions propagate (see get_document_for_processing) so the task
    handler's retry logic can react to them.
    """
    db, bucket = _get_firebase()
    blob = bucket.blob(storage_path)
    blob.reload()
    return blob.download_as_bytes(), blob.content_type


def store_ocr_text(doc_id: str, text: str) -> None:
    """
    Writes the raw OCR-extracted text to the Firestore document so the
    frontend review UI can display it for editing before confirmation.

    Arguments:
        doc_id: Firestore document ID.
        text:   Full extracted text joined from all OCR blocks.
    """
    try:
        db, _ = _get_firebase()
        db.collection("documents").document(doc_id).update({"ocr_text": text})
    except Exception as exc:
        log.warning("Could not store OCR text", extra={"event": {
            "doc_id": doc_id, "error": str(exc),
        }})



def store_document_topic(doc_id: str, topic: str) -> None:
    """
    Writes the AI-classified topic to the Firestore document.
    Called after the embedding pipeline completes successfully.
    """
    try:
        db, _ = _get_firebase()
        db.collection("documents").document(doc_id).update({"topic": topic})
        log.info("Document topic classified", extra={"event": {
            "doc_id": doc_id, "topic": topic,
        }})
    except Exception as exc:
        log.warning("Could not store document topic", extra={"event": {
            "doc_id": doc_id, "error": str(exc),
        }})


def mark_document_error(doc_id: str, stage: str, message: str) -> None:
    """
    Updates a Firestore document status to "error" with structured context.
    Best-effort — logs but does not raise if the update itself fails.

    This is the single emitter of document_processing_failed — it sees
    every document failure, and jsonPayload.stage discriminates the four
    populations (pipeline stage, quality gate, task/infra, reconciler).

    Arguments:
        doc_id:  Firestore document ID.
        stage:   Which pipeline stage failed: "extraction", "embedding",
                 "storage", "quality" (the DQ gate), "stalled" (the
                 reconciler), or "task" (queue/infra failure outside the
                 pipeline itself, e.g. a Storage download or enqueue error).
        message: Human-readable description of what went wrong.
    """
    # BEFORE the write, so the metric counts the failure even when
    # Firestore itself is what is failing.
    log.error("Document processing failed", extra={"event": {
        "event_type": "document_processing_failed",
        "doc_id": doc_id,
        "stage": stage,
        "error": message,
    }})

    try:
        db, _ = _get_firebase()
        db.collection("documents").document(doc_id).update({
            "status": "error",
            "statusUpdatedAt": SERVER_TIMESTAMP,
            "error": {
                "stage":   stage,
                "message": message,
            },
        })

    except Exception as exc:
        log.warning("Could not mark document as error", extra={"event": {
            "doc_id": doc_id, "stage": stage, "error": str(exc),
        }})


def find_stalled_documents(threshold_minutes: int) -> list:
    """
    Returns documents stuck in a non-terminal status past the threshold.

    All Firestore access stays in this module (its single responsibility);
    features/upload/tasks.py owns only the route and the schedule.

    Exceptions propagate. The rationale is NOT that Cloud Scheduler retries
    a 500 — this repo's Scheduler jobs ship with no retry config — but that
    the next */15 tick IS the retry, at a cost of <=15 min of latency.

    Returns:
        [{"doc_id", "file_name", "status", "stamped_at", "owner_id"}]
    """
    db, _ = _get_firebase()

    cutoff = datetime.now(timezone.utc) - timedelta(minutes=threshold_minutes)

    # Positional where() matches every other query in this repo; the
    # 2.26.0 deprecation warning is a repo-wide follow-up, not a
    # one-call-site migration. Firestore `in` caps at 10; 4 is fine.
    query = (
        db.collection("documents")
        .where("status", "in", list(NON_TERMINAL_STATUSES))
        # Bounded sweep — the next tick picks up any remainder.
        .limit(200)
    )

    stalled = []
    for snapshot in query.stream():
        record = snapshot.to_dict() or {}

        # statusUpdatedAt is DE-4's stamp; pre-DE-4 docs only have uploadedAt.
        stamped_at = record.get("statusUpdatedAt") or record.get("uploadedAt")

        # Age is filtered in Python — a range filter on a second field
        # would need a composite index. A doc with NEITHER stamp is
        # stalled by definition.
        if stamped_at is not None and stamped_at > cutoff:
            continue

        stalled.append({
            "doc_id":    snapshot.id,
            "file_name": record.get("fileName", "<unknown>"),
            "status":    record.get("status", "<none>"),
            "stamped_at": stamped_at,
            "owner_id":  record.get("ownerId"),
        })

    return stalled