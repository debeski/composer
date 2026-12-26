"""The request, acknowledgement and result documents of an operation: their names, their size limits, and the redaction and trimming of what goes back to the browser."""

from __future__ import annotations

import json
from datetime import datetime, timezone
from pathlib import Path

from .. import request_files, safe_files
from ..agent_protocol import redact_text
from ..output_utils import strip_terminal_controls
from ..result_size import shorten_diffs, shorten_findings, shorten_logs

REQUEST_FILENAME = "ops-request.json"
ACK_FILENAME = f"{REQUEST_FILENAME}.ack"
RESULT_FILENAME = "ops-result.json"

#: A result document is rendered in a browser; a runaway check must not become a
#: multi-megabyte payload on the runtime volume.
MAX_FINDINGS = 200
MAX_MESSAGE_CHARS = 2000
#: A diff is shown in a browser and stored on the volume; cap it hard.
MAX_DIFF_CHARS = 20000
#: DjangoLux reads no larger document from the runtime volume.
MAX_RESULT_BYTES = 65536


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _atomic_json(path: Path, payload: dict) -> None:
    safe_files.atomic_write_json(path, payload)


def _fit_result(payload: dict) -> dict:
    """``payload`` with its longest diffs, oldest log lines and longest findings cut until the written file can be read."""
    def excess():
        return len(json.dumps(payload, sort_keys=True)) + 1 - MAX_RESULT_BYTES

    shorten_diffs(payload.get("repairs"), excess)
    if isinstance(payload.get("logs"), str):
        shorten_logs(payload, excess)
    shorten_findings(payload.get("findings"), excess)
    return payload


def _read_json(path: Path) -> dict:
    """A request or ack on the runtime volume: never blocks, never follows a link."""
    return request_files.read_object(path)


def _plain(value):
    """Every string in a result as plain text: the panel shows them as text, not a terminal."""
    if isinstance(value, str):
        return strip_terminal_controls(value)
    if isinstance(value, dict):
        return {key: _plain(item) for key, item in value.items()}
    if isinstance(value, list):
        return [_plain(item) for item in value]
    return value


def _trim(findings) -> list:
    """Bound and redact what a result carries back to the browser."""
    clean = []
    for finding in (findings or [])[:MAX_FINDINGS]:
        if not isinstance(finding, dict):
            continue
        entry = {
            "level": str(finding.get("level") or "ok")[:16],
            "name": str(finding.get("name") or "")[:128],
            "message": redact_text(str(finding.get("message") or ""))[:MAX_MESSAGE_CHARS],
        }
        if finding.get("fix"):
            entry["fix"] = redact_text(str(finding["fix"]))[:MAX_MESSAGE_CHARS]
        clean.append(entry)
    return clean
