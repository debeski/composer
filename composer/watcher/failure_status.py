"""The terminal record of a failed update: a deploy status and log line that describe this request only."""

import contextlib
import time
from pathlib import Path
from typing import Optional

from .. import request_files, safe_files
from ..agent_protocol import redact_text
from ..public_text import public_text
from ..volume_files import reached
from .trigger_files import _now_iso

#: How far ahead of this clock a status file's mtime may be and still count as "written since".
FUTURE_MTIME_SLACK = 5.0


def _describes_request(record: dict, token: str, operation_id: str, written, since) -> bool:
    """Is ``record`` about this request rather than an earlier run?

    It is when it names the request (the child's ``request_token``, or the
    ``run_token`` of the DjangoLux run that wrote the request) or its operation.
    A record naming none of them counts when it was written after the request
    began, since a package child publishes its result without a token; one that
    names another operation, or whose mtime is in the future (clock skew, a
    restored file: R2-074), never does.
    """
    recorded_operation = str(record.get("operation_id") or "")
    if token and token in {str(record.get("request_token") or ""), str(record.get("run_token") or "")}:
        return True
    if operation_id and recorded_operation == operation_id:
        return True
    if operation_id and recorded_operation:
        return False
    if since is None or written is None or written > time.time() + FUTURE_MTIME_SLACK:
        return False
    return written >= since


def _publish_terminal_failure(
    status_file: str,
    token: str,
    exit_code: int,
    error: str = "",
    operation_id: str = "",
    since: Optional[float] = None,
) -> str:
    """Guarantee a terminal deploy status after a failed child process; returns the reason it gives.

    The record describes this request only. What the file already says is kept
    when it is about this request (a detailed error the child published, the
    DjangoLux run that handed it over); a record from an earlier run is replaced,
    never merged. ``since`` is when the request began (``time.time()``). The
    request token also lets consumers reject a terminal record from an older
    update.
    """
    target = Path(status_file)
    got = request_files.read_bytes(target, safe_files.MAX_DOCUMENT_BYTES * 4)
    current = request_files.parse_json(got[0]) if got else None
    if isinstance(current, dict):
        written = got[1].st_mtime
    else:
        current, written = {}, None
    if current and not _describes_request(current, token, operation_id, written, since):
        current = {}

    detail = request_files.writable(error).strip()
    if not detail and current.get("status") in ("failed", "rolled_back"):
        detail = request_files.writable(current.get("error")).strip()
    if not detail:
        detail = f"Composer update process exited with status {exit_code}."

    payload = {
        **current,
        "status": "failed",
        "updated_at": _now_iso(),
        "error": public_text(redact_text(detail))[:4000],
        "request_token": token,
        "exit_code": int(exit_code),
    }
    if operation_id:
        payload["operation_id"] = operation_id
    try:
        safe_files.atomic_write_json(target, payload, sort_keys=False)
    except OSError:
        pass
    return detail


def _append_terminal_failure(log_file: Optional[str], error: str):
    """Like the status file, this log is served to anyone."""
    if not log_file:
        return
    with contextlib.suppress(OSError), reached(Path(log_file).parent):
        pass  # A missing folder is made.
    request_files.append_log(log_file, f"\nUpdate failed: {public_text(redact_text(error))}\n")
