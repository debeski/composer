"""The status file a deploy writes for DjangoLux and the resident agent."""

import json
import os
import tempfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

from .agent_protocol import redact_text
from .app_permissions import SHARED_FILE_MODE
from .public_text import public_text


class StatusWriterMixin:
    """Writes a machine-readable deploy status file so another process (a
    Django admin panel, a dashboard, a health probe) can observe what the
    orchestrator is doing without parsing the terminal UI.

    Opt-in: no file is written unless ``--status-file`` or ``COMPOSER_STATUS_FILE``
    is set. Writes are atomic (temp file + replace) so a reader never sees a
    half-written document.
    """

    # Recognized lifecycle states (documented for readers).
    STATUS_STATES = (
        "starting",
        "pulling",
        "pulled",
        "recreating",
        "restarting",
        "migrating",
        "ready",
        "failed",
    )

    def write_status(self, state: str, *, error: Optional[str] = None, extra: Optional[dict] = None):
        # The proxy serves the status and the console log to anyone.
        error = public_text(redact_text(error))[:2000] if error else error
        # Mirror the phase (and any error) into the console log — independent of
        # the status file, so a live progress page can show a readable timeline.
        if hasattr(self, "append_console"):
            self._console_lines = None  # a new phase, whatever stood before
            self.append_console(f"— {state} —")
            if error:
                self.append_console(str(error))
        path = getattr(self, "status_file", None)
        if not path:
            return
        payload = {
            "status": state,
            "updated_at": datetime.now(timezone.utc).isoformat(),
            "composer_version": self.composer_version,
        }
        operation_id = os.environ.get("COMPOSER_OPERATION_ID", "").strip()
        request_token = os.environ.get("COMPOSER_REQUEST_TOKEN", "").strip()
        if operation_id:
            payload["operation_id"] = operation_id
        if request_token:
            payload["request_token"] = request_token
        if self.active_compose_files:
            payload["compose_files"] = list(self.active_compose_files)
        target_images = getattr(self, "gate_images", None)
        if target_images:
            payload["target_images"] = [public_text(image) for image in target_images]
        target_version = getattr(self, "gate_target_version", None)
        if target_version:
            payload["target_version"] = target_version
        active_version = getattr(self, "gate_active_version", None)
        if active_version:
            payload["active_version"] = active_version
        if error:
            payload["error"] = error
        warnings = getattr(self, "deploy_warnings", None)
        if warnings:
            payload["warnings"] = [public_text(redact_text(text))[:1000] for text in warnings]
        if extra:
            payload.update(extra)

        try:
            target = Path(path)
            target.parent.mkdir(parents=True, exist_ok=True)
            fd, tmp = tempfile.mkstemp(
                prefix=f".{target.name}.",
                suffix=".tmp",
                dir=str(target.parent),
            )
            os.fchmod(fd, SHARED_FILE_MODE)
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                json.dump(payload, handle, sort_keys=True)
                handle.write("\n")
            os.replace(tmp, target)
        except Exception:
            # Status reporting must never break a deployment.
            pass
