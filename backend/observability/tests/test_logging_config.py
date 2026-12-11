"""
test_logging_config.py
DE-4: the JSON log line is the alert contract — every log-based metric
filters on jsonPayload.event_type, so the shape is load-bearing.

capsys throughout, never caplog: propagate=False severs the root-logger
handler caplog installs, and caplog holds LogRecords rather than the
formatted line that Cloud Logging actually parses (TRAP B).
"""

import json
import logging
import os
import sys

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..")))

from observability.logging_config import (
    LOGGER_ROOT,
    _StdoutHandler,
    configure_logging,
    get_logger,
)


def _last_line(capsys) -> dict:
    lines = [l for l in capsys.readouterr().out.splitlines() if l.strip()]
    assert lines, "nothing was written to stdout"
    return json.loads(lines[-1])


# ═══════════════════════════════════════════════════════════════════════════
# (a) one line of valid JSON per call, with the fields the filters need
# ═══════════════════════════════════════════════════════════════════════════

def test_emits_one_json_line_with_severity_and_logger(capsys):
    log = get_logger("sample")
    log.error("Something broke", extra={"event": {
        "event_type": "document_processing_failed", "doc_id": "d1",
    }})

    out = capsys.readouterr().out
    lines = [l for l in out.splitlines() if l.strip()]
    assert len(lines) == 1

    payload = json.loads(lines[0])
    assert payload["severity"] == "ERROR"
    assert payload["logger"] == "aitutor.sample"
    assert payload["message"] == "Something broke"
    # extra["event"] merges flat — filters read jsonPayload.<key>
    assert payload["event_type"] == "document_processing_failed"
    assert payload["doc_id"] == "d1"


def test_severity_tracks_levelname(capsys):
    log = get_logger("levels")

    log.info("i")
    assert _last_line(capsys)["severity"] == "INFO"
    log.warning("w")
    assert _last_line(capsys)["severity"] == "WARNING"
    log.error("e")
    assert _last_line(capsys)["severity"] == "ERROR"


def test_event_dict_can_override_a_base_key(capsys):
    log = get_logger("override")
    log.info("base", extra={"event": {"message": "explicit"}})
    assert _last_line(capsys)["message"] == "explicit"


# ═══════════════════════════════════════════════════════════════════════════
# (b) the late-binding handler — this test fails with StreamHandler(sys.stdout)
# ═══════════════════════════════════════════════════════════════════════════

def test_capsys_sees_the_line_pinning_late_bound_stdout(capsys):
    # The handler is built once at first get_logger() and reused across
    # tests; an early-bound stream would make this read empty (TRAP A).
    get_logger("late.binding").info("captured", extra={"event": {"probe": 1}})
    assert _last_line(capsys)["probe"] == 1


def test_handler_stream_is_current_sys_stdout():
    configure_logging()
    handler = next(
        h for h in logging.getLogger(LOGGER_ROOT).handlers
        if isinstance(h, _StdoutHandler)
    )
    assert handler.stream is sys.stdout


# ═══════════════════════════════════════════════════════════════════════════
# (c) idempotent configuration — create_app() runs per test in some suites
# ═══════════════════════════════════════════════════════════════════════════

def test_configure_logging_is_idempotent():
    configure_logging()
    configure_logging()
    configure_logging()

    parent = logging.getLogger(LOGGER_ROOT)
    handlers = [h for h in parent.handlers if isinstance(h, _StdoutHandler)]
    assert len(handlers) == 1
    assert parent.propagate is False


# ═══════════════════════════════════════════════════════════════════════════
# (d) get_logger self-configures — the pinned canary tests never call
# create_app(), so this is their only configuration point (TRAP B)
# ═══════════════════════════════════════════════════════════════════════════

def test_get_logger_alone_emits_to_stdout(capsys):
    logging.getLogger(LOGGER_ROOT).handlers.clear()

    get_logger("self.configure").error("no create_app here", extra={"event": {
        "event_type": "quiz_attempt_persist_failed",
    }})

    payload = _last_line(capsys)
    assert payload["event_type"] == "quiz_attempt_persist_failed"
    assert payload["severity"] == "ERROR"
    # Nothing landed on stderr, where lastResort would have put it.
    assert capsys.readouterr().err == ""
