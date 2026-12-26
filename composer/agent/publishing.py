"""What the agent publishes: its status file for DjangoLux, its capabilities and the snapshot for the control plane, and the maintenance page for the proxy."""

import hashlib
import json
import os
import time
from pathlib import Path
from typing import Any, Dict

from .. import request_files, safe_files, update_policy
from ..agent_protocol import redact_text, utc_now

#: How often the agent puts the published maintenance page back as it should be.
MAINTENANCE_PAGE_RECHECK_SECONDS = 10.0

# DjangoLux's snapshot.json is the largest document the agent reads off the
# shared volume; anything bigger is not a snapshot it wrote.
#: agent-status.json is rewritten at least this often while the agent runs (R2-102).
STATUS_HEARTBEAT_SECONDS = 60
MAX_SNAPSHOT_BYTES = 256 * 1024


class PublishingMixin:
    """Publishes the agent's status, capabilities, snapshot and maintenance page."""

    def capabilities(self) -> Dict[str, Any]:
        return {
            "schema_version": 1,
            "agent_version": self.composer_version,
            "protocol_versions": [1],
            "capabilities": [
                "dlux.image_update",
                "dlux.backup.create",
                "composer.restart",
                "composer.recovery_deploy",
                "agent.rotate_credentials",
                "dlux.snapshot",
            ],
        }

    def publish_agent_status(self, force: bool = False):
        """Write agent-status.json (agent -> DLUX) so the Control Panel tile can
        show live enrollment/connection status regardless of how the agent was
        paired (env bootstrap or UI pairing)."""
        credentials = self.store.load_credentials()
        enrolled = bool(credentials) and not bool(self.store.get_meta("revoked"))
        status = {
            "schema_version": 1,
            "observed_at": utc_now(),
            # The file is rewritten at least this often while the agent runs, so its
            # age says whether the agent is alive (DjangoLux's doctor: older than 3x
            # is stale). Unchanged content alone used to leave it untouched for days.
            "heartbeat_seconds": STATUS_HEARTBEAT_SECONDS,
            "enrolled": enrolled,
            "control_url": self.control_url,
            "agent_id": credentials.get("agent_id") if credentials else "",
            # composer_version is the resident composer-agent binary's own
            # version (its image), distinct from the COMPOSER_VERSION env a
            # panel sees, which is the *deploying* composer that last recreated
            # the stack. agent_version stays as a back-compat alias.
            "composer_version": self.composer_version,
            "agent_version": self.composer_version,
            # The Composer that last deployed this stack, as it injected it into
            # every service's environment. DjangoLux showed it straight from its
            # own environment and lost it whenever web was recreated by anything
            # but a deploy — the variable lives only in containers a Composer
            # run created. Published here it survives that, because the agent is
            # recreated by the deploy itself.
            "deployer_version": os.environ.get("COMPOSER_VERSION", "").strip(),
            # The policy this pair enforces. DjangoLux applies the stricter of it
            # and its own, and warns when they differ (a pair not yet recreated).
            "update_policy": update_policy.current(),
            "enrolled_at": str(self.store.get_meta("enrolled_at") or ""),
            "last_contact_at": str(self.store.get_meta("last_contact_at") or ""),
            "revoked": bool(self.store.get_meta("revoked")),
            "last_enroll": {
                "operation_id": str(self.store.get_meta("last_enroll_operation_id") or ""),
                "state": str(self.store.get_meta("last_enroll_state") or ""),
                "error": str(self.store.get_meta("last_enroll_error") or ""),
                "at": str(self.store.get_meta("last_enroll_at") or ""),
            },
            "last_error": str(self.store.get_meta("last_connection_error") or ""),
        }
        digest = hashlib.sha256(
            json.dumps({k: v for k, v in status.items() if k != "observed_at"}, sort_keys=True).encode("utf-8")
        ).hexdigest()
        now = time.monotonic()
        written = getattr(self, "_status_written_at", None)
        fresh = written is not None and now - written < STATUS_HEARTBEAT_SECONDS
        if not force and fresh and self.store.get_meta("agent_status_digest") == digest:
            return
        self.store.set_meta("agent_status_digest", digest)
        try:
            if self.agent_status_path.is_dir():
                request_files.refuse(self.agent_status_path, "it is a directory")
            self._atomic_json(self.agent_status_path, status)
        except OSError as exc:
            print(f"⚠ could not write {self.agent_status_path.name}: {exc}", flush=True)
        self._status_written_at = now

    def publish_snapshot(self):
        path = self.bridge_dir / "snapshot.json"
        try:
            raw = safe_files.read_bounded(path, MAX_SNAPSHOT_BYTES)
            snapshot = json.loads(raw.decode("utf-8"))
        except (OSError, ValueError, RecursionError):
            return
        if not isinstance(snapshot, dict):
            return
        digest = hashlib.sha256(raw).hexdigest()
        if self.store.get_meta("snapshot_digest") == digest:
            return
        self.store.set_meta("snapshot_digest", digest)
        clean = {
            "schema_version": 1,
            "observed_at": str(snapshot.get("observed_at") or utc_now())[:64],
            "project": snapshot.get("project") if isinstance(snapshot.get("project"), dict) else {},
            "versions": snapshot.get("versions") if isinstance(snapshot.get("versions"), dict) else {},
            "health": snapshot.get("health") if isinstance(snapshot.get("health"), dict) else {},
            "resources": snapshot.get("resources") if isinstance(snapshot.get("resources"), dict) else {},
            "backup": snapshot.get("backup") if isinstance(snapshot.get("backup"), dict) else {},
            "updates": snapshot.get("updates") if isinstance(snapshot.get("updates"), dict) else {},
            "agent": self.capabilities(),
        }
        self.store.queue_outbox("snapshot", clean)

    def publish_capabilities(self):
        capabilities = self.capabilities()
        digest = hashlib.sha256(
            json.dumps(capabilities, sort_keys=True).encode("utf-8")
        ).hexdigest()
        if self.store.get_meta("capabilities_digest") == digest:
            return
        self.store.set_meta("capabilities_digest", digest)
        self.store.queue_outbox("capabilities", capabilities)

    def maybe_publish_maintenance_page(self) -> None:
        if time.monotonic() >= getattr(self, "_next_page_check", 0.0):
            self.publish_maintenance_page()

    def publish_maintenance_page(self) -> None:
        """Put this image's maintenance page on the runtime volume for the proxy.

        On every start, so `agent update` refreshes it, and again every few
        seconds (`maybe_publish_maintenance_page`), so a page an app service
        changed on the shared volume is put back. Failure must not stop the agent.
        """
        from .. import maintenance_page

        self._next_page_check = time.monotonic() + MAINTENANCE_PAGE_RECHECK_SECONDS
        if not Path(self.watch.runtime_root).is_dir():
            return  # no runtime volume here: nothing for the proxy to serve
        try:
            if maintenance_page.publish(self.watch.runtime_root):
                print("✔ maintenance page published", flush=True)
        except OSError as exc:
            print(f"⚠ could not publish the maintenance page: {redact_text(exc)}", flush=True)
