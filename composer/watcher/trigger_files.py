"""The trigger and acknowledgement files on the runtime volume: hardened reads, the request token, and the ack that makes a request run once."""

from datetime import datetime, timezone
from pathlib import Path
from typing import Optional, Tuple

from .. import request_files, safe_files


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def read_trigger(trigger: Path) -> Tuple[Optional[str], dict]:
    """``(token, request)`` from one hardened read of a trigger, or ``(None, {})``.

    A JSON object's ``token`` is the token; any other regular file stands for
    its modification time. A FIFO, symlink or oversized entry is refused
    (``request_files``), so a planted one can never block the loop.
    """
    got = request_files.read_bytes(trigger)
    if got is None:
        return None, {}
    data, info = got
    value = request_files.parse_json(data)
    value = value if isinstance(value, dict) else {}
    token = str(value.get("token") or "").strip()
    return token or f"mtime:{info.st_mtime_ns}", value


def _read_request_token(trigger: Path) -> Optional[str]:
    return read_trigger(trigger)[0]


def read_request(trigger: Path) -> dict:
    return read_trigger(trigger)[1]


def _read_ack(ack: Path) -> dict:
    return request_files.read_object(ack)


def _read_ack_token(ack: Path) -> Optional[str]:
    token = str(_read_ack(ack).get("token") or "").strip()
    return token or None


def _write_ack(ack: Path, token: str, exit_code: int, operation_id: str = "",
               recent: Optional[request_files.RecentTokens] = None):
    payload = {
        "token": token,
        "exit_code": exit_code,
        "finished_at": datetime.now(timezone.utc).isoformat(),
    }
    if operation_id:
        payload["operation_id"] = operation_id
    if recent is not None:
        payload["recent_tokens"] = recent.persisted()
    try:
        safe_files.atomic_write_json(ack, payload, sort_keys=False)
    except OSError:
        pass
