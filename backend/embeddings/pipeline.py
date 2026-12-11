"""
pipeline.py
Orchestrates the full document processing pipeline:
  file bytes → chunk → embed → Qdrant → Firestore status update

Each stage updates the Firestore doc status so the React frontend can
display live progress via an onSnapshot listener.

PDF status progression:
  processing → extracting → embedding → storing → ready

Image and audio status progression:
  processing → extracting → pending_review
    (user confirms OCR text / transcript)
  pending_review → embedding → storing → ready

Runs inside a Cloud Tasks-delivered request (backend/features/upload/tasks.py),
or a local in-process thread when no queue is configured. Both entry points
return their terminal-or-transient outcome ("ready" | "pending_review" |
"error") instead of None, so the task handler can decide whether to retry —
see TRAP D in docs/de.phase3.md: this pipeline never raises on its own
failures, so detection has to happen on the return value.

Every invocation is one PipelineRun (DE-4 / D8): each stage is timed and
logged as it closes, and one pipeline_runs record is written at the
terminal outcome. finish() is ALWAYS called after a stage block has
closed — a return expression is evaluated before __exit__, so a finish()
inside a `with run.stage(...)` body silently drops the dying stage.
"""

import os
import sys
import tempfile

# ── Path setup (module level so imports below resolve correctly) ──────────────

def _add_to_path(directory: str) -> None:
    abs_dir = os.path.abspath(directory)
    if abs_dir not in sys.path:
        sys.path.insert(0, abs_dir)

_base = os.path.dirname(__file__)
for _rel in [".", ".."]:
    _add_to_path(os.path.join(_base, _rel))

# ── Module-level imports (patchable by tests) ─────────────────────────────────

from processing.processing.chunker import chunk_pdf, chunk_text
from processing.processing.ocr import extract_text_from_image
from embeddings.embedder import embed_chunks
from embeddings.qdrant_store import store_embeddings
from features.upload.firebase_storage import (
    update_document_status,
    mark_document_ready,
    mark_document_error,
    store_ocr_text,
    store_document_topic,
)
from features.upload.transcriber import transcribe
from embeddings.quality import validate_chunks
from observability.lineage import PipelineRun
from observability.logging_config import get_logger

log = get_logger(__name__)

IMAGE_MIME_TYPES = {"image/jpeg", "image/png"}
AUDIO_MIME_TYPES = {"audio/mpeg", "audio/mp4", "audio/x-m4a", "audio/wav"}

# Temp-file suffix per audio mimetype — the transcription provider reads
# the file from disk and some providers infer format from the extension.
AUDIO_SUFFIXES = {
    "audio/mpeg":  ".mp3",
    "audio/mp4":   ".m4a",
    "audio/x-m4a": ".m4a",
    "audio/wav":   ".wav",
}

LOW_CONFIDENCE_THRESHOLD = 0.70

# Enough violations to diagnose the batch without an unbounded message.
MAX_REPORTED_VIOLATIONS = 5


def _quality_message(violations: list) -> str:
    """Joins DQ violations into one capped, countable error message."""
    shown = "; ".join(violations[:MAX_REPORTED_VIOLATIONS])
    if len(violations) > MAX_REPORTED_VIOLATIONS:
        shown += f"; … and {len(violations) - MAX_REPORTED_VIOLATIONS} more"
    return f"Quality gate failed ({len(violations)} violation(s)): {shown}"


def _mean_confidence(chunks: list) -> float:
    """Returns the average OCR confidence across all blocks, or 1.0 if unavailable."""
    scores = [
        c["metadata"]["confidence"]
        for c in chunks
        if isinstance(c.get("metadata"), dict) and "confidence" in c["metadata"]
    ]
    return sum(scores) / len(scores) if scores else 1.0

def process_document(
    file_bytes: bytes,
    uid: str,
    file_name: str,
    doc_id: str,
    mimetype: str = "application/pdf",
    trigger: str = "upload",
    attempt: int = 0,
) -> str:
    """
    Full pipeline: raw file bytes → chunks → embeddings → Qdrant → Firestore.

    Writes a status update to Firestore before each stage so the frontend
    can show live progress. On failure, writes a structured error with the
    stage name and a human-readable message.

    Arguments:
        file_bytes: Raw bytes of the uploaded file.
        uid:        Firebase UID of the uploading user.
        file_name:  Original filename as uploaded.
        doc_id:     Firestore document ID to update throughout processing.
        mimetype:   "application/pdf", an IMAGE_MIME_TYPES entry, or an
                    AUDIO_MIME_TYPES entry; anything else is rejected.
        trigger:    Lineage trigger — an ALLOWED_TRIGGERS value.
        attempt:    PRIOR delivery attempts; 0 on first delivery.

    Returns:
        "ready" | "pending_review" | "error" — never raises on a pipeline
        failure (each stage catches its own exceptions and records them
        via mark_document_error); the return value is the only signal.
    """
    run = PipelineRun(doc_id, file_name, trigger, attempt)

    is_supported = (
        mimetype == "application/pdf"
        or mimetype in IMAGE_MIME_TYPES
        or mimetype in AUDIO_MIME_TYPES
    )
    if not is_supported:
        message = f"Unsupported file type: {mimetype}."
        mark_document_error(doc_id, stage="extraction", message=message)
        # A rejected type is still a real attempt — it gets a record.
        return run.finish("error", error_stage="extraction", error_message=message)

    # ── Stage 1: Extraction ───────────────────────────────────────────────
    # `early` carries an outcome OUT of the stage block. finish() is never
    # called inside one: the return expression would be evaluated before
    # __exit__, dropping the stage the run died in.
    update_document_status(doc_id, "extracting")
    chunks = None
    early = None

    with run.stage("extracting"):
        try:
            if mimetype in IMAGE_MIME_TYPES:
                # ── Image path: OCR via Google Vision API ─────────────────
                run.log("INFO", f"Running OCR on '{file_name}'")
                chunks = extract_text_from_image(file_bytes, mimetype)

                if not chunks:
                    message = "No text could be extracted from the image."
                    mark_document_error(doc_id, stage="extraction", message=message)
                    early = ("error", "extraction", message)
                else:
                    # Write combined text to Firestore and wait for user
                    # confirmation. Embedding happens in
                    # process_confirmed_ocr_text() once confirmed.
                    ocr_text = "\n\n".join(c["text"] for c in chunks)
                    store_ocr_text(doc_id, ocr_text)

                    avg_conf = _mean_confidence(chunks)
                    extra = None
                    if avg_conf < LOW_CONFIDENCE_THRESHOLD:
                        extra = {
                            "ocr_warning": (
                                f"Low OCR confidence ({avg_conf:.0%}). "
                                "The extracted text may contain errors — review carefully before confirming."
                            )
                        }
                    update_document_status(doc_id, "pending_review", extra)
                    run.log("INFO", f"OCR complete for '{file_name}' — awaiting review")
                    early = ("pending_review", None, None)

            elif mimetype in AUDIO_MIME_TYPES:
                # ── Audio path: transcription via configured provider ─────
                run.log("INFO", f"Transcribing '{file_name}'")
                suffix = AUDIO_SUFFIXES.get(mimetype, ".mp3")
                with tempfile.NamedTemporaryFile(suffix=suffix, delete=False) as tmp:
                    tmp.write(file_bytes)
                    tmp_path = tmp.name

                try:
                    transcript = transcribe(tmp_path)
                finally:
                    os.unlink(tmp_path)

                if not transcript or not transcript.strip():
                    message = "No speech could be transcribed from the audio."
                    mark_document_error(doc_id, stage="extraction", message=message)
                    early = ("error", "extraction", message)
                else:
                    # Same field/status OCR text uses — audio is "just text"
                    # from here on, so embedding/summarizer/quiz need zero
                    # changes.
                    store_ocr_text(doc_id, transcript)
                    update_document_status(doc_id, "pending_review")
                    run.log("INFO", f"Transcription complete for '{file_name}' — awaiting review")
                    early = ("pending_review", None, None)

            else:
                # ── PDF path: chunk via Unstructured API ──────────────────
                with tempfile.NamedTemporaryFile(suffix=".pdf", delete=False) as tmp:
                    tmp.write(file_bytes)
                    tmp_path = tmp.name

                try:
                    run.log("INFO", f"Extracting '{file_name}'")
                    chunks = chunk_pdf(tmp_path)
                finally:
                    os.unlink(tmp_path)

                # Belongs to the PDF branch — the earlier dedent only
                # worked because image/audio returned before reaching it.
                if not chunks:
                    message = "No text could be extracted. The PDF may be image-based or empty."
                    mark_document_error(doc_id, stage="extraction", message=message)
                    early = ("error", "extraction", message)

        except Exception as exc:
            run.log("ERROR", f"Extraction failed for '{file_name}': {exc}")
            mark_document_error(doc_id, stage="extraction", message=str(exc))
            early = ("error", "extraction", str(exc))

    if early:
        outcome, error_stage, error_message = early
        return run.finish(outcome, error_stage=error_stage, error_message=error_message)

    # ── Stage 2: Embedding ────────────────────────────────────────────────
    update_document_status(doc_id, "embedding")
    early = None

    with run.stage("embedding"):
        try:
            run.log("INFO", f"Embedding {len(chunks)} chunks")
            chunks = embed_chunks(chunks)

        except Exception as exc:
            run.log("ERROR", f"Embedding failed for '{file_name}': {exc}")
            mark_document_error(doc_id, stage="embedding", message=str(exc))
            early = ("error", "embedding", str(exc))

    if early:
        outcome, error_stage, error_message = early
        return run.finish(outcome, error_stage=error_stage, error_message=error_message)

    # ── Quality gate (D7): nothing reaches Qdrant unvalidated ─────────────
    violations = validate_chunks(chunks)
    if violations:
        message = _quality_message(violations)
        run.log("ERROR", f"Quality gate failed for '{file_name}'", violations=len(violations))
        mark_document_error(doc_id, stage="quality", message=message)
        return run.finish(
            "error",
            chunk_count=len(chunks),
            error_stage="quality",
            error_message=message,
        )

    # ── Stage 3: Storage ──────────────────────────────────────────────────
    update_document_status(doc_id, "storing")
    early = None
    vector_ids = []

    with run.stage("storing"):
        try:
            run.log("INFO", "Storing embeddings in Qdrant")
            vector_ids = store_embeddings(
                chunks,
                uid=uid,
                file_name=file_name,
                doc_id=doc_id,
            )

        except Exception as exc:
            run.log("ERROR", f"Storage failed for '{file_name}': {exc}")
            mark_document_error(doc_id, stage="storage", message=str(exc))
            early = ("error", "storage", str(exc))

    if early:
        outcome, error_stage, error_message = early
        return run.finish(
            outcome,
            chunk_count=len(chunks),
            error_stage=error_stage,
            error_message=error_message,
        )

    # Done
    mark_document_ready(doc_id, vector_ids)
    run.log("INFO", f"Done — '{file_name}': {len(vector_ids)} vectors stored")

    # Best-effort — a classification failure must not undo a ready doc.
    try:
        from features.quizgen.topic_classifier import classify_document_topic
        topic = classify_document_topic(doc_id)
        store_document_topic(doc_id, topic)
    except Exception as exc:
        run.log("WARNING", f"Topic classification failed for '{file_name}': {exc}")

    return run.finish("ready", chunk_count=len(chunks), vector_count=len(vector_ids))


def process_confirmed_ocr_text(
    text: str,
    uid: str,
    file_name: str,
    doc_id: str,
    trigger: str = "ocr_confirm",
    attempt: int = 0,
) -> str:
    """
    Entry point for the embedding pipeline after a user confirms their OCR text.

    Chunks the confirmed text with chunk_text(), then passes the result through
    the same embed_chunks() → store_embeddings() stages used by the PDF path,
    ensuring identical chunk structure and embedding behaviour across both types.

    Arguments:
        text:      Confirmed (possibly edited) OCR text.
        uid:       Firebase UID of the document owner.
        file_name: Original image filename.
        doc_id:    Firestore document ID to update throughout.
        trigger:   Lineage trigger — an ALLOWED_TRIGGERS value.
        attempt:   PRIOR delivery attempts; 0 on first delivery.

    Returns:
        "ready" | "error" — see process_document's docstring; the same
        never-raises contract applies here.

    This entry point has NO extracting stage — the text is already
    confirmed, so its stages map legitimately differs in shape from
    process_document's.
    """
    run = PipelineRun(doc_id, file_name, trigger, attempt)

    # ── Stage 2: Embedding ────────────────────────────────────────────────
    update_document_status(doc_id, "embedding")
    chunks = None
    early = None

    with run.stage("embedding"):
        try:
            chunks = chunk_text(text)
            if not chunks:
                message = "No text to embed. The confirmed text may be empty."
                mark_document_error(doc_id, stage="embedding", message=message)
                early = ("error", "embedding", message)
            else:
                run.log("INFO", f"Embedding {len(chunks)} confirmed OCR chunks for '{file_name}'")
                chunks = embed_chunks(chunks)

        except Exception as exc:
            run.log("ERROR", f"Embedding failed for '{file_name}': {exc}")
            mark_document_error(doc_id, stage="embedding", message=str(exc))
            early = ("error", "embedding", str(exc))

    if early:
        outcome, error_stage, error_message = early
        return run.finish(outcome, error_stage=error_stage, error_message=error_message)

    # ── Quality gate (D7): nothing reaches Qdrant unvalidated ─────────────
    violations = validate_chunks(chunks)
    if violations:
        message = _quality_message(violations)
        run.log("ERROR", f"Quality gate failed for '{file_name}'", violations=len(violations))
        mark_document_error(doc_id, stage="quality", message=message)
        return run.finish(
            "error",
            chunk_count=len(chunks),
            error_stage="quality",
            error_message=message,
        )

    # ── Stage 3: Qdrant Storage ───────────────────────────────────────────
    update_document_status(doc_id, "storing")
    early = None
    vector_ids = []

    with run.stage("storing"):
        try:
            run.log("INFO", f"Storing confirmed OCR embeddings for '{file_name}'")
            vector_ids = store_embeddings(
                chunks,
                uid=uid,
                file_name=file_name,
                doc_id=doc_id,
            )

        except Exception as exc:
            run.log("ERROR", f"Storage failed for '{file_name}': {exc}")
            mark_document_error(doc_id, stage="storage", message=str(exc))
            early = ("error", "storage", str(exc))

    if early:
        outcome, error_stage, error_message = early
        return run.finish(
            outcome,
            chunk_count=len(chunks),
            error_stage=error_stage,
            error_message=error_message,
        )

    mark_document_ready(doc_id, vector_ids)
    run.log("INFO", f"Done — '{file_name}': {len(vector_ids)} confirmed OCR vectors stored")

    try:
        from features.quizgen.topic_classifier import classify_document_topic
        topic = classify_document_topic(doc_id)
        store_document_topic(doc_id, topic)
    except Exception as exc:
        run.log("WARNING", f"Topic classification failed for '{file_name}': {exc}")

    return run.finish("ready", chunk_count=len(chunks), vector_count=len(vector_ids))
