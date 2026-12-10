"""
redrive_stranded.py
Re-enqueues documents stuck in non-terminal processing states.

Narrow preview of DE-7's backfill CLI, built for one job: drain the
documents stranded by the thread fallback that ran in production
between 2026-08-04 and the DE-3 queue cutover. Those docs have
durable bytes in Storage and a Firestore record, but no vectors and
no error — nothing redrives them on its own.

Dry-run by default. Requires the queue to be wired, because the
thread fallback is exactly what stranded them in the first place.

Usage:
    python3 tools/redrive_stranded.py                 # report only
    python3 tools/redrive_stranded.py --apply         # enqueue
    python3 tools/redrive_stranded.py --min-age-minutes 60
"""

import argparse
import os
import sys
from datetime import datetime, timedelta, timezone

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

# Statuses the pipeline passes through but never rests in.
# pending_review is excluded: it waits on a human, not on us.
NON_TERMINAL_STATUSES = ["processing", "extracting", "embedding", "storing"]


def find_stranded(db, min_age_minutes: int) -> list:
    """Returns stranded doc records older than the age threshold."""
    cutoff = datetime.now(timezone.utc) - timedelta(minutes=min_age_minutes)

    # Firestore `in` caps at 10; 4 values is fine and auto-indexed.
    query = db.collection("documents").where("status", "in", NON_TERMINAL_STATUSES)

    stranded = []
    for snapshot in query.stream():
        record = snapshot.to_dict() or {}

        # statusUpdatedAt lands with DE-4; fall back until then.
        stamped_at = record.get("statusUpdatedAt") or record.get("uploadedAt")

        # No timestamp at all means ancient by definition.
        if stamped_at is not None and stamped_at > cutoff:
            continue

        stranded.append({
            "doc_id": snapshot.id,
            "file_name": record.get("fileName", "<unknown>"),
            "status": record.get("status", "<none>"),
            "stamped_at": stamped_at,
            "owner_id": record.get("ownerId"),
            "vector_count": len(record.get("vectorIds") or []),
        })

    stranded.sort(key=lambda r: (r["stamped_at"] is None, r["stamped_at"]))
    return stranded


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--apply", action="store_true",
                        help="actually enqueue (default is dry-run)")
    parser.add_argument("--min-age-minutes", type=int, default=30,
                        help="skip docs touched more recently (default 30)")
    args = parser.parse_args()

    from dotenv import load_dotenv
    load_dotenv(os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..", ".env")))

    # Without the queue, enqueue silently spawns a local thread and
    # runs the whole pipeline on this laptop — reporting success
    # while changing nothing in prod. Fail loudly instead.
    if args.apply and not os.getenv("TASKS_QUEUE"):
        print("ERROR: TASKS_QUEUE is not set in this environment.", file=sys.stderr)
        print("       Redriving now would run the pipeline locally on a", file=sys.stderr)
        print("       thread, which is the failure this tool repairs.", file=sys.stderr)
        print("       Run infra/enable_queue.sh, then export TASKS_QUEUE.", file=sys.stderr)
        return 2

    from security.firebase_admin_config import db

    stranded = find_stranded(db, args.min_age_minutes)

    if not stranded:
        print(f"No documents stranded longer than {args.min_age_minutes}m.")
        return 0

    print(f"{len(stranded)} stranded document(s) older than {args.min_age_minutes}m:\n")
    print(f"  {'doc_id':24} {'status':12} {'vec':>4}  file")
    for record in stranded:
        print(f"  {record['doc_id']:24} {record['status']:12} "
              f"{record['vector_count']:>4}  {record['file_name'][:40]}")

    if not args.apply:
        print("\nDry run — nothing enqueued. Re-run with --apply.")
        return 0

    from features.upload.tasks import enqueue_process_document

    print()
    failed = 0
    for record in stranded:
        try:
            path = enqueue_process_document(record["doc_id"], "backfill")
            print(f"  enqueued  {record['doc_id']}  via {path}")
        except Exception as exc:
            failed += 1
            print(f"  FAILED    {record['doc_id']}: {exc}", file=sys.stderr)

    print(f"\nEnqueued {len(stranded) - failed}/{len(stranded)}.")
    print("Watch status reach 'ready' or 'error'; both are terminal.")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
