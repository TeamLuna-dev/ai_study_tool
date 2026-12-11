"""
logging_config.py
Structured JSON logging for Cloud Run (DE-4 / D8 in docs/de.phase2.md).

Cloud Run parses single-line JSON on stdout into jsonPayload and honors
a "severity" key — the same mechanism the repo's two hand-rolled
print(json.dumps(...)) ERROR lines already relied on. That is why this
uses stdlib logging with a JSON formatter and no google-cloud-logging
client: no new dependency, no transport thread, no new failure mode in
a process whose logs already arrive parsed.

Usage:
    from observability.logging_config import get_logger
    log = get_logger(__name__)
    log.error("Quiz attempt persist failed", extra={"event": {...}})

Everything lands under the private "aitutor" parent logger with
propagate=False, so werkzeug/gunicorn lines are never JSON-wrapped.
That also severs pytest's caplog (it hangs off the root logger) —
every DE-4 log test uses capsys instead. See TRAP A/B in Appendix G.
"""

import json
import logging
import sys

# Private parent — NOT the root logger, so framework lines stay raw.
LOGGER_ROOT = "aitutor"


class _StdoutHandler(logging.StreamHandler):
    """
    StreamHandler that resolves sys.stdout at emit time.

    A plain StreamHandler(sys.stdout) captures the stream object when the
    handler is built. pytest swaps sys.stdout per test, so an early-bound
    handler writes to the original stream and BOTH capsys and capfd read
    empty — while a manual run still looks correct. Reproduced on this
    tree; this subclass is mandatory, not a stylistic preference.
    """

    def __init__(self):
        super().__init__(sys.stdout)

    @property
    def stream(self):
        # Late binding: whatever sys.stdout is at emit time.
        return sys.stdout

    @stream.setter
    def stream(self, value):
        # No-op — the property above is the only source of truth.
        pass


class JsonFormatter(logging.Formatter):
    """
    Renders one log record as exactly one line of JSON.

    "severity" comes from levelname (Cloud Logging reads it), "logger"
    from record.name, giving Logs Explorer an emitter filter the event
    registry would otherwise promise and be unable to deliver.
    """

    def format(self, record: logging.LogRecord) -> str:
        # ** merges last so a caller can override any base key.
        return json.dumps({
            "severity": record.levelname,
            "logger": record.name,
            "message": record.getMessage(),
            **getattr(record, "event", {}),
        })


def configure_logging() -> None:
    """
    Attaches one JSON stdout handler to the "aitutor" parent logger.

    Idempotent: create_app() runs once per test in several suites, so
    handlers must never stack.
    """
    parent = logging.getLogger(LOGGER_ROOT)

    for handler in parent.handlers:
        if isinstance(handler, _StdoutHandler):
            return

    handler = _StdoutHandler()
    handler.setFormatter(JsonFormatter())
    parent.addHandler(handler)
    parent.setLevel(logging.INFO)
    # Root would double-wrap werkzeug/gunicorn output.
    parent.propagate = False


def get_logger(name: str) -> logging.Logger:
    """
    Returns a configured "aitutor.<name>" logger.

    The self-configure is load-bearing, not a convenience: the two test
    files carrying the pinned JSON-line assertions build a bare Flask app
    and never call create_app(). Without it, propagate=False plus no
    handler routes through logging.lastResort — unformatted text on
    STDERR, which no jsonPayload.event_type alert filter can ever match.
    """
    configure_logging()
    return logging.getLogger(f"{LOGGER_ROOT}.{name}")
