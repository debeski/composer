import hashlib
import json
import os
import random
import subprocess
import sys
import threading
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, Optional

from . import request_files, safe_files, update_policy
from .app_permissions import SHARED_UMASK, share_runtime_dirs
from .agent_protocol import MAX_EVENT_TEXT, ProtocolError, redact_text, utc_now, validate_command
from .agent_store import AgentStore
from .control_client import ControlPlaneClient, ControlPlaneError
from .dlux_runtime import folders_again
from .service_selection import (
    PROTECTED_RESTART_SERVICES,
    join_service_list,
    parse_service_list,
)
from .version import read_composer_version
from .volume_files import for_children, volume_folder, volume_of, volume_root
from .watcher import WatchRuntime

#: How often the agent puts the published maintenance page back as it should be.
MAINTENANCE_PAGE_RECHECK_SECONDS = 10.0

# DjangoLux's snapshot.json is the largest document the agent reads off the
# shared volume; anything bigger is not a snapshot it wrote.
#: agent-status.json is rewritten at least this often while the agent runs (R2-102).
STATUS_HEARTBEAT_SECONDS = 60
MAX_SNAPSHOT_BYTES = 256 * 1024


class ComposerAgent:
    def __init__(self, args):
        self.args = args
        self.composer_version = read_composer_version()
        configured_control_url = self._normalize_control_url(
            args.control_url or os.environ.get("COMPOSER_CONTROL_URL") or ""
        )
        self.enrollment_token = str(
            args.enrollment_token or os.environ.get("COMPOSER_ENROLLMENT_TOKEN") or ""
        ).strip()
        state_dir = (
            args.state_dir
            or os.environ.get("COMPOSER_AGENT_STATE_DIR")
            or "/var/lib/composer-agent"
        )
        self.store = AgentStore(state_dir)
        persisted_control_url = self._normalize_control_url(
            self.store.get_meta("control_url")
        )
        credentials = self.store.load_credentials()
        enrolled = bool(credentials) and not bool(self.store.get_meta("revoked"))
        if enrolled and persisted_control_url:
            self.control_url = persisted_control_url
        else:
            self.control_url = configured_control_url or persisted_control_url
            if enrolled and self.control_url:
                self.store.set_meta("control_url", self.control_url)
        trigger = Path(args.trigger_file)
        if not args.status_file:
            args.status_file = str(trigger.with_name("deploy-status.json"))
        if not args.availability_file and args.check_image:
            args.availability_file = str(trigger.with_name("image-available.json"))
        self.bridge_dir = Path(
            args.bridge_dir or trigger.parent / "agent"
        )
        self.bridge_requests = self.bridge_dir / "requests"
        self.bridge_results = self.bridge_dir / "results"
        volume_of(trigger.parent)
        volume_root(self.bridge_dir)
        for folder in (trigger.parent, self.bridge_dir, self.bridge_requests, self.bridge_results):
            volume_folder(folder)
        if trigger.parent.name == "state":
            folders_again(trigger.parent.parent)
        share_runtime_dirs(
            trigger.parent.parent, trigger.parent, self.bridge_dir, self.bridge_requests, self.bridge_results
        )
        # UI-driven pairing bridge files (DjangoLux <-> agent, sibling of snapshot.json):
        #   enroll-request.json : DLUX -> agent  (control_url + one-use pairing code)
        #   agent-status.json   : agent -> DLUX  (enrollment/connection status for the tile)
        self.enroll_request_path = self.bridge_dir / "enroll-request.json"
        self.agent_status_path = self.bridge_dir / "agent-status.json"
        self.watch = WatchRuntime(args)
        self._relay = None
        self._next_page_check = 0.0
        self.args.log_file = self.watch.log_file
        self.client = self._build_client(self.control_url)
        self.stop_event = threading.Event()
        self.poll_thread: Optional[threading.Thread] = None
        self.relay_thread: Optional[threading.Thread] = None
        self._outbox_backoff = 0.0
        self._outbox_retry_at = 0.0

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

    def _poll_control_plane(self):
        backoff = 1.0
        while not self.stop_event.is_set():
            try:
                credentials = self.ensure_enrolled()
                if not self.client or not credentials:
                    self.stop_event.wait(5)
                    continue
                command = self.client.next_command(credentials, wait_seconds=25)
                self.store.set_meta("last_contact_at", utc_now())
                self.store.set_meta("revoked", "")
                backoff = 1.0
                self._outbox_backoff = 0.0
                self._outbox_retry_at = 0.0
                if command:
                    self.store.enqueue_command(validate_command(command))
            except ProtocolError as exc:
                self.store.set_meta("last_protocol_error", redact_text(exc))
            except ControlPlaneError as exc:
                if exc.status in {401, 403}:
                    self.store.set_meta("revoked", utc_now())
                    backoff = max(backoff, 30.0)
                self.store.set_meta("last_connection_error", redact_text(exc))
                self.stop_event.wait(backoff + random.random())
                backoff = min(60.0, backoff * 2)
            except Exception as exc:
                self.store.set_meta("last_connection_error", redact_text(exc))
                self.stop_event.wait(backoff + random.random())
                backoff = min(60.0, backoff * 2)

    def start_poller(self):
        if not self.client or self.args.once:
            return
        if self.poll_thread and self.poll_thread.is_alive():
            return
        self.poll_thread = threading.Thread(
            target=self._poll_control_plane,
            name="composer-control-poller",
            daemon=True,
        )
        self.poll_thread.start()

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
        except (ValueError, RecursionError):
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
            except (OSError, ValueError, RecursionError):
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

    def _outbox_failed(self):
        self._outbox_backoff = min(60.0, max(1.0, self._outbox_backoff * 2))
        self._outbox_retry_at = time.monotonic() + self._outbox_backoff + random.random()

    def flush_outbox(self):
        if not self.client:
            return
        credentials = self.store.load_credentials()
        if not credentials:
            return
        if time.monotonic() < self._outbox_retry_at:
            return
        for item in self.store.pending_outbox():
            try:
                if item["kind"] == "event":
                    self.client.post_event(credentials, item["operation_id"], item["body"])
                elif item["kind"] == "snapshot":
                    self.client.post_snapshot(credentials, item["body"])
                elif item["kind"] == "local_operation":
                    self.client.post_local_operation(credentials, item["body"])
                elif item["kind"] == "capabilities":
                    self.client.put_capabilities(credentials, item["body"])
                else:
                    self.store.acknowledge_outbox(item["id"])
                    continue
            except ControlPlaneError as exc:
                self.store.set_meta("last_connection_error", redact_text(exc))
                if (
                    exc.status == 409
                    and item["kind"] == "event"
                    and item["body"].get("state") == "accepted"
                ):
                    self.store.set_command_state(item["operation_id"], "cancelled")
                    self.store.acknowledge_outbox(item["id"])
                else:
                    self._outbox_failed()
                break
            self.store.acknowledge_outbox(item["id"])
            self.store.set_meta("last_contact_at", utc_now())
            self._outbox_backoff = 0.0

    def _deadline_expired(self, value: str) -> bool:
        if not value:
            return False
        try:
            parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
            if parsed.tzinfo is None:
                parsed = parsed.replace(tzinfo=timezone.utc)
            return parsed <= datetime.now(timezone.utc)
        except ValueError:
            return True

    def _child_env(self, operation_id: str) -> dict:
        env = {**os.environ, **for_children(Path(self.args.trigger_file).parent)}
        env["COMPOSER_OPERATION_ID"] = operation_id
        excluded = parse_service_list(env.get("COMPOSER_EXCLUDE_SERVICES"))
        for service in ("composer-agent", "composer-updater", "docker-socket-proxy"):
            if service not in excluded:
                excluded.append(service)
        env["COMPOSER_EXCLUDE_SERVICES"] = join_service_list(excluded)
        if self.args.status_file:
            env["COMPOSER_STATUS_FILE"] = self.args.status_file
        if self.args.log_file:
            env["COMPOSER_LOG_FILE"] = self.args.log_file
        return env

    def _run_child(self, command: Dict[str, Any]) -> tuple[int, str]:
        operation_id = command["operation_id"]
        action = command["action"]
        if action == "composer.recovery_deploy" and not update_policy.allows(update_policy.IMAGE_UPDATE):
            # A recovery deploy is a full `composer update`: it pulls images.
            return update_policy.REFUSED_EXIT, update_policy.refusal(update_policy.IMAGE_UPDATE)
        # Executor mode: the agent holds no Docker authority. Restart/recovery are
        # synchronous, so delegate over the private socket and report the
        # executor's exit code exactly as the legacy path would. The executor
        # re-validates (the security boundary). No executor configured => legacy.
        from . import executor_client
        if executor_client.executor_configured():
            if action == "composer.restart":
                return executor_client.run_operation(
                    "restart",
                    {"service": str(command["payload"].get("service") or "")},
                    operation_id,
                )
            return executor_client.run_operation(
                "recovery_deploy",
                {
                    "force": bool(command["payload"].get("force")),
                    "reason": str(command["payload"].get("reason") or "recovery"),
                },
                operation_id,
            )
        env = self._child_env(operation_id)
        argv = [sys.executable, "-m", "composer"]
        if action == "composer.restart":
            service = command["payload"]["service"]
            protected = PROTECTED_RESTART_SERVICES | set(
                parse_service_list(env.get("COMPOSER_EXCLUDE_SERVICES"))
            )
            allowed = [
                item
                for item in parse_service_list(os.environ.get("COMPOSER_AGENT_RESTART_SERVICES"))
                if item not in protected
            ]
            if service in protected:
                return 2, f"Service '{service}' is protected from remote restart."
            if service and service not in allowed:
                return 2, f"Service '{service}' is not in COMPOSER_AGENT_RESTART_SERVICES."
            if not service and not allowed:
                return 2, "Project restart is disabled because no restart allowlist is configured."
            argv.append("restart")
            if service:
                argv.append(service)
            else:
                env["COMPOSER_RESTART_SERVICES"] = join_service_list(allowed)
        else:
            argv.append("update")
            if command["payload"].get("force"):
                argv.append("--force")
        if self.args.dev:
            argv.append("-d")
        if self.args.file:
            argv.extend(["-f", self.args.file])
        try:
            return subprocess.run(argv, env=env).returncode, ""
        except OSError as exc:
            return 127, f"Composer process could not start: {exc}"

    def execute_received_command(self):
        if self.store.has_running_command():
            return
        command = self.store.accepted_command()
        if command and self.client and self.store.has_pending_event(command["operation_id"], "accepted"):
            return
        if command is None:
            command = self.store.next_received()
            if not command:
                return
            operation_id = command["operation_id"]
            if self._deadline_expired(command.get("deadline_at", "")):
                self.store.transition(operation_id, "failed", {"error": "Command deadline expired."})
                return
            self.store.transition(operation_id, "accepted")
            if self.client:
                return
        if not command:
            return
        operation_id = command["operation_id"]
        if command["action"] in {
            "dlux.image_update", "dlux.package_update", "dlux.backup.create"
        }:
            self._bridge_request(command)
            self.store.transition(operation_id, "running", {"phase": "awaiting_dlux"})
            return
        if command["action"] == "agent.rotate_credentials":
            self._rotate_credentials(operation_id)
            return
        self.store.transition(operation_id, "running")
        exit_code, error = self._run_child(command)
        detail = {"exit_code": exit_code}
        if error:
            detail["error"] = redact_text(error)
        if self.args.log_file:
            try:
                tail = safe_files.read_tail(self.args.log_file, MAX_EVENT_TEXT)
                detail["log"] = redact_text(tail.decode("utf-8", "replace"))
            except OSError:
                pass
        self.store.transition(operation_id, "succeeded" if exit_code == 0 else "failed", detail)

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

    def publish_capabilities(self):
        capabilities = self.capabilities()
        digest = hashlib.sha256(
            json.dumps(capabilities, sort_keys=True).encode("utf-8")
        ).hexdigest()
        if self.store.get_meta("capabilities_digest") == digest:
            return
        self.store.set_meta("capabilities_digest", digest)
        self.store.queue_outbox("capabilities", capabilities)

    def _is_command(self, operation_id: str) -> bool:
        """Whether the control plane sent this operation; its ids are UUIDs."""
        try:
            uuid.UUID(operation_id)
        except ValueError:
            return False
        return bool(self.store.command_state(operation_id))

    def _report_local_update(self, token: str, operation_id: str, exit_code: int):
        """Report a completed image update to the control plane. Same reporting
        the legacy inline path did, factored so the executor-mode observer reuses
        it."""
        if self._is_command(operation_id):
            self.store.transition(
                operation_id,
                "running",
                {"phase": "awaiting_dlux_finalization", "composer_exit_code": exit_code},
            )
            return
        local_id = str(uuid.uuid5(uuid.NAMESPACE_URL, f"composer-local:{token}"))
        self.store.queue_outbox(
            "local_operation",
            {
                "schema_version": 1,
                "operation_id": local_id,
                "action": "dlux.image_update",
                "source": "local",
                "request_token": token,
                "state": "succeeded" if exit_code == 0 else "failed",
                "exit_code": exit_code,
                "observed_at": utc_now(),
            },
            local_id,
        )

    def _observe_executor_update(self):
        """Executor mode: the executor performs the update; the agent only reads
        the completion ack (no Docker) and reports it, de-duped by token so a
        restart never re-reports. Seeds the marker on first sight so a
        pre-existing ack is treated as already handled."""
        ack = self.watch.read_ack()
        token = request_files.document_token(ack)
        if not token:
            return
        last = self.store.get_meta("last_reported_ack_token")
        if not last:
            # First sight: treat any pre-existing ack as already handled so a
            # fresh agent does not re-report a completion from before it started.
            self.store.set_meta("last_reported_ack_token", token)
            return
        if token == last:
            return
        operation_id = str(ack.get("operation_id") or "").strip()
        try:
            exit_code = int(ack.get("exit_code", 0) or 0)
        except (TypeError, ValueError, OverflowError):
            exit_code = 1
        self._report_local_update(token, operation_id, exit_code)
        self.store.set_meta("last_reported_ack_token", token)
        # The executor deployed it, so nothing refreshed the availability
        # document — republish now instead of advertising the update the
        # deployment just installed.
        self.watch.maybe_check_availability(force=True)

    def _staged_package_update(self, mode, version, token, operation_id):
        """Fetch here, swap there — the two halves of an inline update.

        This agent has the egress the executor deliberately lacks; the executor
        has the Docker authority this agent deliberately lacks. So the wheel is
        fetched and verified here, onto the shared runtime volume, and only its
        identity crosses the private socket. Returns ``(exit_code, detail)`` for
        `WatchRuntime.process_package`, whose ack contract is unchanged.
        """
        from . import executor_client
        from .dlux_package_stage import stage_release
        from .package_report import PackageReport

        operation = operation_id or str(uuid.uuid4())
        if mode == "rollback":
            # A rollback restores a release already on the volume: no network,
            # nothing to stage, nothing to hand over but the request itself.
            return executor_client.run_operation("dlux_package_rollback", {}, operation)
        PackageReport(self.args.status_file, token=token, operation_id=operation).step(
            "downloading", f"Downloading and verifying DjangoLux {version}".strip())
        try:
            staged = stage_release(self.watch.runtime_root, version)
        except Exception as exc:
            return 1, f"Could not stage the DjangoLux release: {redact_text(exc)}"
        print(
            f"⟳ staged DjangoLux {staged['version']} for the executor", flush=True
        )
        return executor_client.run_operation("dlux_package_apply", staged, operation)

    def _process_package_request(self, runner=None) -> None:
        """Own the package trigger: DjangoLux refuses to queue a second request
        while one is pending, so an unacknowledged one is a permanent wedge."""
        package = self.watch.pending_package_request()
        if not package:
            return
        operation_id = str(package.get("operation_id") or "").strip()
        if self._is_command(operation_id):
            self.store.transition(operation_id, "running", {"phase": "dlux_package_update"})
        exit_code = self.watch.process_package(package, runner=runner)
        self._report_local_update(str(package.get("token") or ""), operation_id, exit_code)

    def process_local_update(self):
        # Executor mode: the executor owns the trigger-watched image update; the
        # agent holds no Docker authority and only observes the result. Inline
        # package updates are the exception — the executor cannot fetch a wheel
        # from a network it is not on — so the agent stages the release and hands
        # the swap over the socket.
        from . import executor_client
        if executor_client.executor_configured():
            self._observe_executor_update()
            self._process_package_request(self._staged_package_update)
            return
        request = self.watch.pending_request()
        if request:
            operation_id = str(request.get("operation_id") or "").strip()
            if self._is_command(operation_id):
                self.store.transition(operation_id, "running", {"phase": "composer_deploy"})
            exit_code = self.watch.process(request)
            token = str(request.get("token") or "")
            self._report_local_update(token, operation_id, exit_code)
            return
        # No executor to defer to, so this loop runs the update itself: on the
        # agent-only topology it holds both the network and Docker authority.
        self._process_package_request()

    def process_relay(self):
        """Answer egress-relay requests. A stack with no runtime volume has nothing to answer."""
        state_dir = Path(self.args.trigger_file).parent
        if not state_dir.is_dir():
            return
        if self._relay is None:
            from .relay import RelayResponder

            relay_dir = os.environ.get("COMPOSER_RELAY_DIR") or str(Path.cwd() / "relay")
            self._relay = RelayResponder(
                state_dir, self.store.root, Path(relay_dir), composer_version=self.composer_version,
            )
        self._relay.answer()

    def start_relay(self):
        """Answer the relay from its own thread, so no check or update holds it.

        The loop's PyPI attestation and registry checks, and an update it runs,
        can each take minutes (S4: the first package check after start-up held
        relay requests for about five). ``--once`` answers inline instead.
        """
        if self.args.once or (self.relay_thread and self.relay_thread.is_alive()):
            return
        self.relay_thread = threading.Thread(target=self._serve_relay, name="composer-relay", daemon=True)
        self.relay_thread.start()

    def _serve_relay(self):
        while not self.stop_event.is_set():
            try:
                self.process_relay()
            except Exception as exc:  # noqa: BLE001 - the relay thread must outlive a fault
                print(f"⚠ relay failed: {type(exc).__name__}", flush=True)
            self.stop_event.wait(max(1.0, float(self.args.interval)))

    def maybe_publish_maintenance_page(self) -> None:
        if time.monotonic() >= getattr(self, "_next_page_check", 0.0):
            self.publish_maintenance_page()

    def run_once(self):
        self.maybe_publish_maintenance_page()
        self.watch.apply_check_policy()
        self.watch.maybe_answer_check_request()
        self.watch.maybe_answer_ops_request()
        if self.relay_thread is None:
            self.process_relay()
        self.watch.maybe_check_availability()
        self.watch.maybe_check_package_availability()
        self.process_enroll_request()
        self.process_pending_rotation()
        self.process_local_update()
        self.process_bridge_results()
        self.publish_snapshot()
        self.publish_capabilities()
        self.execute_received_command()
        self.flush_outbox()
        self.publish_agent_status()

    def publish_maintenance_page(self) -> None:
        """Put this image's maintenance page on the runtime volume for the proxy.

        On every start, so `agent update` refreshes it, and again every few
        seconds (`maybe_publish_maintenance_page`), so a page an app service
        changed on the shared volume is put back. Failure must not stop the agent.
        """
        from . import maintenance_page

        self._next_page_check = time.monotonic() + MAINTENANCE_PAGE_RECHECK_SECONDS
        if not Path(self.watch.runtime_root).is_dir():
            return  # no runtime volume here: nothing for the proxy to serve
        try:
            if maintenance_page.publish(self.watch.runtime_root):
                print("✔ maintenance page published", flush=True)
        except OSError as exc:
            print(f"⚠ could not publish the maintenance page: {redact_text(exc)}", flush=True)

    def run(self) -> int:
        if self.args.once and self.client:
            try:
                credentials = self.ensure_enrolled()
                if credentials:
                    command = self.client.next_command(credentials, wait_seconds=0)
                    if command:
                        self.store.enqueue_command(validate_command(command))
            except (ControlPlaneError, ProtocolError, ValueError) as exc:
                self.store.set_meta("last_connection_error", redact_text(exc))
        self.start_relay()
        self.publish_maintenance_page()
        self.start_poller()
        print(
            f"👁 composer agent — trigger={self.watch.trigger}"
            + (f" · control={self.control_url}" if self.control_url else " · local-only"),
            flush=True,
        )
        try:
            while not self.stop_event.is_set():
                self.run_once()
                if self.args.once:
                    return 0
                self.stop_event.wait(max(1.0, float(self.args.interval)))
            return 0
        except KeyboardInterrupt:
            return 130
        finally:
            self.stop_event.set()
            for thread in (self.poll_thread, self.relay_thread):
                if thread:
                    thread.join(timeout=2)


def run_agent(args) -> int:
    os.umask(SHARED_UMASK)
    try:
        return ComposerAgent(args).run()
    except (OSError, ValueError) as exc:
        print(f"✖ composer agent: {redact_text(exc)}", file=sys.stderr)
        return 2
