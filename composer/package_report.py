"""What a DjangoLux update is doing, told while it works and once at its end.

Two files on the runtime volume, both replaced whole at every step:

- ``state/deploy-status.json``: the step, the versions and, at a failure, one line
  on why (``failure_hints.public_text``). The proxy serves it to anyone, so the
  maintenance page and an open Updates card can follow while ``web`` is down.
- ``state/package-update-result.json``: the outcome with the whole failure (the
  services' state and their last log lines). No proxy serves it; DjangoLux's worker
  reads it for the administrators.

Both name the request they belong to, so a reader never takes an earlier update
for this one. Reporting must never break an update: a file that cannot be written
is left alone.
"""

from __future__ import annotations

import os
from datetime import datetime, timezone
from pathlib import Path
from typing import List

from . import request_files, safe_files
from .agent_protocol import redact_text
from .failure_hints import one_line
from .public_text import public_text
from .version import read_composer_version

RESULT_FILENAME = "package-update-result.json"
REQUEST_FILENAME = "package-update-request.json"
KIND = "package"

#: Each step as a status the maintenance page and DjangoLux's card know.
STATUS = {
    "downloading": "downloading",
    "resolving": "checking",
    "image-floor": "verifying",
    "backing-up": "backing_up",
    "staging": "staging",
    "activating": "switching",
    "restore-image": "switching",
    "pointer-set-aside": "switching",
    "restarting": "restarting",
    "health-check": "verifying_health",
    "pruning": "verifying_health",
    "quarantine-cleared": "verifying_health",
    "rolling-back": "rolling_back",
    "rollback-health-check": "rolling_back",
}
LOG_LINES = 40
LINE_LIMIT = 500
DETAIL_LIMIT = 16000
#: Every character of the detail can take six bytes in JSON.
RESULT_BYTES = 1024 * 1024
#: From the first of these steps on, the stack no longer runs what it ran before.
_SWAPPED = frozenset({"activating", "restore-image", "pointer-set-aside"})


def pending_request_token(state_dir) -> str:
    """The token of the update DjangoLux asked for and nobody has answered yet, or ''.

    The executor is told an operation id only; DjangoLux and its page know the
    update by the token of the request file.
    """
    folder = Path(state_dir)
    token = str(request_files.read_object(folder / REQUEST_FILENAME).get("token") or "").strip()
    answered = str(request_files.read_object(folder / f"{REQUEST_FILENAME}.ack").get("token") or "").strip()
    return "" if token == answered else token


class PackageReport:
    """Writes the two files for one update; does nothing without a status file."""

    def __init__(self, status_file, *, mode: str = "apply", token: str = "", operation_id: str = ""):
        self.path = Path(status_file) if status_file else None
        self.lines: List[str] = []
        self.swapped = False
        self.last_step = ""
        self.status = {}
        self.common = {"kind": KIND, "mode": mode, "composer_version": read_composer_version()}
        if self.path is None:
            return
        token = token or os.environ.get("COMPOSER_REQUEST_TOKEN", "").strip() or pending_request_token(self.path.parent)
        operation_id = operation_id or os.environ.get("COMPOSER_OPERATION_ID", "").strip()
        if token:
            self.common["request_token"] = token
        if operation_id:
            self.common["operation_id"] = operation_id
        if token:
            # The agent downloads and the executor goes on: one update, one log.
            earlier = request_files.read_object(self.path, RESULT_BYTES)
            if earlier.get("kind") == KIND and earlier.get("request_token") == token and isinstance(earlier.get("log"), list):
                self.lines = [str(line) for line in earlier["log"]][-LOG_LINES:]

    def note(self, message: str) -> None:
        """One more line of the log the card shows."""
        line = one_line(redact_text(message))[:LINE_LIMIT]
        if line and (not self.lines or self.lines[-1] != line):
            self.lines = (self.lines + [line])[-LOG_LINES:]

    def step(self, name: str, message: str = "") -> None:
        self.note(message)
        self.last_step = message or name
        self.swapped = self.swapped or name in _SWAPPED
        status = STATUS.get(name)
        if status:
            self.status = {"status": status, "step": name}
            self._write(self.path, self.status)

    def waiting(self, message: str) -> None:
        """Why the step it is at takes a while, shown while it waits."""
        self.note(message)
        if self.status:
            self._write(self.path, self.status)

    def where(self) -> str:
        return f"at the step “{self.last_step}”" if self.last_step else "before its first step"

    def finish(self, result) -> None:
        """The outcome: ``completed``, ``rolled_back`` (an update undone by itself) or ``failed``."""
        message = one_line(redact_text(result.message))
        status = "completed" if result.ok else ("rolled_back" if result.rolled_back and not result.critical else "failed")
        self.note(message)
        outcome = {**result.as_dict(), "message": message, "status": status}
        if not result.ok:
            outcome["error"] = message
        # DjangoLux before 1.20.0b2 reads the outcome here and shows a rolled-back update as completed.
        self._write(self.path, {key: value for key, value in outcome.items() if key != "rolled_back" or result.ok})
        if self.path is not None:
            self._write(self.path.with_name(RESULT_FILENAME),
                        {**outcome, "detail": redact_text(result.detail, DETAIL_LIMIT)}, public=False)

    def _write(self, path, payload, public=True) -> None:
        if path is None:
            return
        payload = {"log": self.lines, **payload}
        if public:
            payload = {
                **payload, "log": [public_text(line) for line in payload["log"]],
                **{key: public_text(payload[key]) for key in ("message", "error") if payload.get(key)},
            }
        try:
            safe_files.atomic_write_json(path, {
                **self.common, "updated_at": datetime.now(timezone.utc).isoformat(), **payload,
            })
        except OSError:
            pass


def read_result(state_dir, *, operation_id: str = "") -> dict:
    """The outcome the update of ``operation_id`` left on the volume, or {}."""
    found = request_files.read_object(Path(state_dir) / RESULT_FILENAME, RESULT_BYTES)
    return found if operation_id and str(found.get("operation_id") or "") == operation_id else {}
