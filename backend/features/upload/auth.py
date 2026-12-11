"""
auth.py
Handles only Firebase token verification.

DEV_MODE bypasses real Firebase verification so the endpoint can be built
and tested without a Firebase project set up. When Firebase is ready:
  1. Set DEV_MODE=false in .env
  2. Set GOOGLE_APPLICATION_CREDENTIALS to your service account path
  3. Nothing else needs to change
"""

import os
import firebase_admin
from firebase_admin import auth

from observability.logging_config import get_logger

log = get_logger(__name__)

# ---------------------------------------------------------------------------
# Dev mode — reads from .env via python-dotenv (loaded in main.py)
# DEV_MODE=true  → skips Firebase, returns a hardcoded test UID
# DEV_MODE=false → verifies the real Firebase token
# Default is false: an unset DEV_MODE in a deployed env must never
# silently accept every request as DEV_UID. Local dev sets it in .env.
# ---------------------------------------------------------------------------
DEV_MODE = os.getenv("DEV_MODE", "false").lower() == "true"
DEV_UID  = os.getenv("DEV_UID", "test-user-123")

# Only initialise Firebase when not in dev mode.
# Delegate to firebase_admin_config so the storage bucket is also configured.
if not DEV_MODE:
    import sys as _sys
    import os as _os
    _backend_dir = _os.path.abspath(_os.path.join(_os.path.dirname(__file__), "..", ".."))
    if _backend_dir not in _sys.path:
        _sys.path.insert(0, _backend_dir)
    from security import firebase_admin_config  # noqa: F401 — initialises firebase_admin with storage bucket


def verify_firebase_token(request):
    """
    Extracts and verifies the Firebase ID token from the
    Authorization: Bearer <token> header.

    In DEV_MODE, skips verification entirely and returns DEV_UID.

    Args:
        request: Flask request object.

    Returns:
        (uid, None)            on success.
        (None, error_message)  on failure.
    """
    # ── Dev mode bypass ───────────────────────────────────────────────────
    if DEV_MODE:
        # WARNING, not INFO: this line firing in prod is an auth bypass.
        log.warning("DEV_MODE — skipping Firebase auth", extra={"event": {
            "user_id": DEV_UID,
        }})
        return DEV_UID, None

    # ── Production: verify real token ────────────────────────────────────
    auth_header = request.headers.get("Authorization", "")

    if not auth_header.startswith("Bearer "):
        return None, "Missing or malformed Authorization header."

    token = auth_header.split("Bearer ")[1].strip()

    try:
        decoded = auth.verify_id_token(token)
        return decoded["uid"], None
    except Exception as exc:
        return None, f"Invalid or expired token: {exc}"