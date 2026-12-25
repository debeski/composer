"""The typed spool shared with DjangoLux: commands handed over as request files, and the results DjangoLux writes back."""

import hashlib
import json
from pathlib import Path
from typing import Any, Dict

from .. import safe_files
from ..agent_protocol import redact_text, utc_now


class BridgeMixin:
    """Writes bridge requests and turns bridge results into command transitions."""

    def _atomic_json(self, path: Path, payload: Dict[str, Any]):
        safe_files.atomic_write_json(path, payload)

    def _bridge_request(self, command: Dict[str, Any]):
        operation_id = command["operation_id"]
        request = {
            "schema_version": 1,
            "operation_id": operation_id,
            "action": command["action"],
            "created_at": command["created_at"] or utc_now(),
            "actor": command["actor"],
            "payload": command["payload"],
        }
        self._atomic_json(self.bridge_requests / f"{operation_id}.json", request)

    @staticmethod
    def _safe_bridge_detail(value: Dict[str, Any]) -> Dict[str, Any]:
        allowed = {
            "status",
            "message",
            "error",
            "image_token",
            "target_version",
            "backup_token",
            "updated_at",
        }
        detail = {}
        for key in allowed:
            if key in value:
                item = value[key]
                detail[key] = redact_text(item) if isinstance(item, str) else item
        return detail

    def process_bridge_results(self):
        for command in self.store.running_commands():
            if command["action"] not in {
                "dlux.image_update", "dlux.package_update", "dlux.backup.create"
            }:
                continue
            operation_id = command["operation_id"]
            path = self.bridge_results / f"{operation_id}.json"
            try:
                raw = safe_files.read_bounded(path)
                value = json.loads(raw.decode("utf-8"))
            except (OSError, UnicodeDecodeError, ValueError):
                continue
            if not isinstance(value, dict) or str(value.get("operation_id")) != operation_id:
                continue
            digest = hashlib.sha256(raw).hexdigest()
            meta_key = f"bridge_result:{operation_id}"
            if self.store.get_meta(meta_key) == digest:
                continue
            self.store.set_meta(meta_key, digest)
            status = str(value.get("status") or "").strip().lower()
            detail = self._safe_bridge_detail(value)
            if status in {"completed", "succeeded"}:
                self.store.transition(operation_id, "succeeded", detail)
            elif status in {"failed", "rejected"}:
                self.store.transition(operation_id, "failed", detail)
            else:
                self.store.transition(operation_id, "running", detail)
