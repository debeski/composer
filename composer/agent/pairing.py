"""Enrollment with a control plane: the pinned control URL, the pairing request DjangoLux drops, and the two-phase credential rotation."""

import json
import uuid
from typing import Any, Dict, Optional

from .. import safe_files
from ..agent_protocol import ProtocolError, redact_text, utc_now
from ..control_client import ControlPlaneClient, ControlPlaneError


class PairingMixin:
    """Enrolls the agent, pins its control URL and rotates its credentials."""

    @staticmethod
    def _normalize_control_url(control_url: Any) -> str:
        return str(control_url or "").strip().rstrip("/")

    def _build_client(self, control_url: str) -> Optional[ControlPlaneClient]:
        control_url = str(control_url or "").strip()
        if not control_url:
            return None
        return ControlPlaneClient(
            control_url,
            allow_http_localhost=bool(self.args.allow_http_localhost),
        )

    def ensure_enrolled(self) -> Optional[Dict[str, str]]:
        credentials = self.store.load_credentials()
        revoked = bool(self.store.get_meta("revoked"))
        if (credentials and not revoked) or not self.client or not self.enrollment_token:
            return credentials
        credentials = self.client.enroll(self.enrollment_token, self.capabilities())
        self.store.save_credentials(credentials["agent_id"], credentials["secret"])
        self.store.set_meta("enrolled_at", utc_now())
        self.store.set_meta("revoked", "")
        self._adopt_control_url(self.control_url, allow_rebind=True)
        return credentials

    def _adopt_control_url(self, control_url: str, *, allow_rebind: bool = False):
        control_url = self._normalize_control_url(control_url)
        if not control_url:
            return
        pinned_control_url = self._normalize_control_url(
            self.store.get_meta("control_url")
        )
        credentials = self.store.load_credentials()
        enrolled = bool(credentials) and not bool(self.store.get_meta("revoked"))
        if (
            enrolled
            and control_url != pinned_control_url
            and not allow_rebind
        ):
            raise ProtocolError(
                "Control URL is pinned; revoke and re-enroll or reset local agent state."
            )
        self.control_url = control_url
        self.store.set_meta("control_url", control_url)
        self.client = self._build_client(control_url)
        self.start_poller()

    def process_enroll_request(self):
        """UI-driven pairing: DjangoLux drops an enroll-request.json carrying the
        control URL and a one-use pairing code; redeem it via the standard enroll
        endpoint (the pairing code *is* the enrollment token), persist durable
        credentials, and record the outcome for the DLUX tile."""
        try:
            raw = safe_files.read_bounded(self.enroll_request_path)
        except OSError:
            return
        try:
            request = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, ValueError):
            return
        if not isinstance(request, dict) or request.get("schema_version") != 1:
            return
        try:
            operation_id = str(uuid.UUID(str(request.get("operation_id") or "")))
        except ValueError:
            return

        # Idempotent: never redeem the same pairing request twice.
        meta_key = f"enroll_request:{operation_id}"
        if self.store.get_meta(meta_key):
            return

        control_url = self._normalize_control_url(
            request.get("control_url")
        ) or self.control_url
        pairing_code = str(request.get("pairing_code") or "").strip()

        credentials = self.store.load_credentials()
        revoked = bool(self.store.get_meta("revoked"))
        if credentials and not revoked:
            self.store.set_meta(meta_key, utc_now())
            try:
                self._adopt_control_url(control_url)
            except ProtocolError as exc:
                self._record_enroll_outcome(
                    operation_id, "error", redact_text(exc)
                )
                return
            self._record_enroll_outcome(operation_id, "ok")
            return

        if not control_url or not pairing_code:
            self.store.set_meta(meta_key, utc_now())
            self._record_enroll_outcome(operation_id, "error", "Missing control URL or pairing code.")
            return

        try:
            client = self._build_client(control_url)
            credentials = client.enroll(pairing_code, self.capabilities())
        except (ControlPlaneError, ProtocolError, OSError, ValueError) as exc:
            self.store.set_meta(meta_key, utc_now())
            self._record_enroll_outcome(operation_id, "error", redact_text(exc))
            return

        self.store.save_credentials(credentials["agent_id"], credentials["secret"])
        self.store.set_meta("enrolled_at", utc_now())
        self.store.set_meta("revoked", "")
        self.store.set_meta(meta_key, utc_now())
        self._adopt_control_url(control_url, allow_rebind=True)
        self._record_enroll_outcome(operation_id, "ok")

    def _record_enroll_outcome(self, operation_id: str, state: str, error: str = ""):
        self.store.set_meta("last_enroll_operation_id", operation_id)
        self.store.set_meta("last_enroll_state", state)
        self.store.set_meta("last_enroll_error", error or "")
        self.store.set_meta("last_enroll_at", utc_now())
        self.publish_agent_status(force=True)

    def _rotate_credentials(self, operation_id: str):
        credentials = self.store.load_credentials()
        if not self.client or not credentials:
            self.store.transition(operation_id, "failed", {"error": "Agent is not enrolled."})
            return
        self.store.transition(operation_id, "running")
        try:
            rotated = self.client.begin_rotation(credentials)
            self.store.stage_credentials(
                operation_id,
                rotated["agent_id"],
                rotated["secret"],
                rotated["rotation_id"],
            )
        except (ControlPlaneError, OSError) as exc:
            self.store.transition(operation_id, "failed", {"error": redact_text(exc)})
            return
        self.process_pending_rotation()

    def process_pending_rotation(self):
        pending = self.store.pending_credentials()
        if not pending or not self.client:
            return
        credentials = {"agent_id": pending["agent_id"], "secret": pending["secret"]}
        try:
            self.client.confirm_rotation(credentials, pending["rotation_id"])
        except ControlPlaneError as exc:
            self.store.set_meta("last_connection_error", redact_text(exc))
            if exc.status in {400, 409}:
                self.store.clear_pending_credentials()
                self.store.transition(
                    pending["operation_id"],
                    "failed",
                    {"error": "Credential rotation expired or was rejected."},
                )
            return
        self.store.promote_pending_credentials()
        self.store.transition(pending["operation_id"], "succeeded")
