"""Commands from the control plane: accepting them one at a time and running a restart or a recovery deploy, through the executor or as a child process."""

import os
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict

from .. import safe_files, update_policy
from ..agent_protocol import MAX_EVENT_TEXT, redact_text
from ..service_selection import join_service_list, parse_service_list, PROTECTED_RESTART_SERVICES
from ..volume_files import for_children


class RemoteCommandsMixin:
    """Accepts, runs and reports one control-plane command at a time."""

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
        from .. import executor_client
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
