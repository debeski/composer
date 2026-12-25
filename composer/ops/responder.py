"""The table of operations that exist, and the responder that answers one request at a time, once per token."""

from __future__ import annotations

from pathlib import Path
from typing import Optional

from .. import request_files
from ..agent_protocol import redact_text
from ..output_utils import strip_terminal_controls
from .deployment_check import _apply_fixes, _preview_fixes, _run_check
from .documents import (
    _atomic_json, _now, _plain, _read_json, ACK_FILENAME, MAX_MESSAGE_CHARS, REQUEST_FILENAME, RESULT_FILENAME,
)
from .logs import _tail_logs
from .resident_composer import _check_resident, _update_resident_pair
from .services import _list_services, _restart_service

#: operation name -> callable. Nothing outside this table can run.
HANDLERS = {
    "check": lambda runtime, request: _run_check(runtime),
    "agent-check": lambda runtime, request: _check_resident(runtime),
    "check-fix-preview": lambda runtime, request: _preview_fixes(runtime),
    "check-fix-apply": _apply_fixes,
    "agent-update": lambda runtime, request: _update_resident_pair(
        runtime, request, Path(runtime.package_trigger.parent) / REQUEST_FILENAME,
    ),
    "services": lambda runtime, request: _list_services(runtime),
    "service-restart": lambda runtime, request: _restart_service(runtime, request, op="restart"),
    "service-start": lambda runtime, request: _restart_service(runtime, request, op="start"),
    "service-stop": lambda runtime, request: _restart_service(runtime, request, op="stop"),
    "service-recreate": lambda runtime, request: _restart_service(runtime, request, op="recreate"),
    "logs-tail": _tail_logs,
}


class OpsResponder:
    """Answers one DjangoLux operation request per tick, at most once each."""

    def __init__(self, runtime):
        self.runtime = runtime
        state_dir = runtime.package_trigger.parent
        self.request = state_dir / REQUEST_FILENAME
        self.ack = state_dir / ACK_FILENAME
        self.result = state_dir / RESULT_FILENAME
        ack = _read_json(self.ack)
        self.last_token: Optional[str] = str(ack.get("token") or "") or None
        # Once per token: a replay of any recent token is skipped, not only the last.
        self.seen = request_files.RecentTokens.from_ack(ack)

    def pending(self) -> Optional[dict]:
        request = _read_json(self.request)
        token = str(request.get("token") or "").strip()
        if not token or token == self.last_token or token in self.seen:
            return None
        return request

    def _remember(self, token: str) -> None:
        self.seen.add(token)
        self.last_token = token

    def answer(self) -> Optional[str]:
        """Perform a pending operation and publish its result. Never raises."""
        request = self.pending()
        if request is None:
            return None
        token = str(request["token"])
        operation = str(request.get("operation") or "").strip().lower()
        handler = HANDLERS.get(operation)
        error = ""
        result = {"exit_code": 2, "findings": []}
        if handler is None:
            error = (
                f"This Composer does not perform the operation {operation!r}. "
                "Update Composer, or run it on the host."
            )
        else:
            try:
                answer = handler(self.runtime, request)
            except ValueError as exc:
                # A refusal: the operator is told why, and nothing was written.
                error = redact_text(str(exc))[:MAX_MESSAGE_CHARS]
            except Exception as exc:  # noqa: BLE001 - reported, never raised at the loop
                error = f"The operation failed: {redact_text(str(exc))}"[:MAX_MESSAGE_CHARS]
            else:
                if isinstance(answer, dict):
                    result = answer
                else:
                    error = f"The operation {operation!r} returned no usable result."

        if isinstance(result, dict) and result.pop("deferred", False) and not error:
            # The helper container owns this answer. Remember the token so the
            # loop does not start it twice while it runs.
            self._remember(token)
            return token
        error = strip_terminal_controls(error)
        payload = {
            "schema_version": 1,
            "token": token,
            "operation": operation,
            "finished_at": _now(),
            "error": error,
            **_plain(result),
        }
        # Result first, then the ack: DjangoLux reads the result only after it
        # sees the ack, so an ack can never point at a result that is not there.
        try:
            _atomic_json(self.result, payload)
            _atomic_json(self.ack, {
                "token": token,
                "operation": operation,
                "exit_code": payload.get("exit_code", 0),
                "error": error,
                "finished_at": payload["finished_at"],
                "recent_tokens": self.seen.persisted_with(token),
            })
        except OSError as exc:
            print(f"⚠ operation {operation} could not be published: {redact_text(str(exc))}", flush=True)
            return None
        self._remember(token)
        return token
