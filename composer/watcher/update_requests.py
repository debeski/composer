"""The update requests: finding a new image or package request, running its child process and acknowledging it whatever happens."""

import subprocess
import sys
import time

from .. import request_files, safe_files, update_policy
from ..agent_protocol import redact_text
from ..failure_hints import public_text
from .failure_status import _append_terminal_failure, _publish_terminal_failure
from .trigger_files import _read_ack, _write_ack, read_trigger


class UpdateRequestsMixin:
    """Runs each image or package update request once and acknowledges it."""

    def pending_request(self):
        token, value = read_trigger(self.trigger)
        if not token or token == self.last_token or token in self.seen_tokens:
            return None
        value["token"] = token
        return value

    def pending_package_request(self):
        token, value = read_trigger(self.package_trigger)
        if not token or token == self.last_package_token or token in self.seen_package_tokens:
            return None
        value["token"] = token
        return value

    def run_package_child(self, mode: str, version: str, token: str, operation_id: str):
        """The local update: this process has both the network and Docker.

        Returns ``(exit_code, launch_error)``. `composer agent watch` and the agent-only
        topology use this; the hardened topology substitutes a runner that stages
        here and swaps in the executor (see `AgentRuntime`).
        """
        action = "rollback" if mode == "rollback" else "update"
        child = [sys.executable, "-m", "composer", "dlux", action]
        if version:
            child.extend(["--version", version])
        if self.args.dev:
            child.append("-d")
        if self.args.file:
            child.extend(["-f", self.args.file])
        if self.args.status_file:
            child.extend(["--status-file", self.args.status_file])
        child_env = self.env.copy()
        child_env["COMPOSER_REQUEST_TOKEN"] = token
        if operation_id:
            child_env["COMPOSER_OPERATION_ID"] = operation_id
        try:
            return subprocess.run(child, env=child_env).returncode, ""
        except (OSError, subprocess.SubprocessError) as exc:
            return 127, f"Composer dlux {action} process could not start: {exc}"

    def process_package(self, request: dict, runner=None) -> int:
        """Run an inline DjangoLux update for a request DjangoLux wrote.

        Mirrors `process()`: run the update, ack the token whatever happens, and
        never let an unreadable request wedge the loop. The runner owns the
        rollback decision — see composer/dlux_package_update/.
        """
        with self.work_lock:
            return self._process_package(request, runner)

    def _process_package(self, request: dict, runner=None) -> int:
        token = str(request["token"])
        operation_id = str(request.get("operation_id") or "").strip()
        payload = request.get("payload") if isinstance(request.get("payload"), dict) else {}
        mode = str(payload.get("mode") or request.get("mode") or "apply").strip().lower()
        if mode not in {"apply", "rollback"}:
            mode = "apply"
        version = str(payload.get("target_version") or request.get("target_version") or "").strip()

        label = f"{mode} {version}".strip()
        started = time.time()
        run = runner or self.run_package_child
        try:
            print(f"⟳ dlux package update {token} — {label}", flush=True)
            if mode == "apply" and not update_policy.allows(update_policy.INLINE_UPDATE):
                exit_code = update_policy.REFUSED_EXIT
                launch_error = update_policy.refusal(update_policy.INLINE_UPDATE)
            else:
                exit_code, launch_error = run(mode, version, token, operation_id)
        except Exception as exc:  # noqa: BLE001 - whatever the run does, the request is acknowledged
            exit_code, launch_error = 1, f"Composer dlux {mode} could not run: {exc}"
        if exit_code != 0:
            fallback = launch_error or (
                f"Composer dlux {mode} exited with status {exit_code}."
            )
            if launch_error:
                print(f"✖ {redact_text(launch_error)}", flush=True)
            if self.args.status_file:
                fallback = _publish_terminal_failure(
                    self.args.status_file, token, exit_code,
                    error=public_text(launch_error), operation_id=operation_id, since=started,
                )
            # Like the status file, this log is served to anyone.
            _append_terminal_failure(self.log_file, public_text(fallback))
        self.seen_package_tokens.add(token)
        _write_ack(self.package_ack, token, exit_code, operation_id=operation_id,
                   recent=self.seen_package_tokens)
        self.last_package_token = token
        # exit 3 is the orchestrator's "needs a human" signal; keep it distinct
        # in the log so an operator is not told a broken deployment is "failed".
        state = "ready" if exit_code == 0 else (
            "NEEDS ATTENTION (rollback unhealthy)" if exit_code == 3 else f"failed (exit {exit_code})"
        )
        print(f"✔ dlux package update {token} → {state}", flush=True)
        # Re-publish immediately: after a successful swap the previous report
        # still advertises the version just installed.
        self.maybe_check_package_availability(force=True)
        return exit_code

    def read_package_ack(self) -> dict:
        """The inline package update's completion ack, or {}. Reads only."""
        return _read_ack(self.package_ack)

    def read_ack(self) -> dict:
        """Return the last completion ack ({token, exit_code, operation_id}) or {}.

        Reads only — the agent uses this to observe an update the executor
        performed, so it can report completion without holding Docker authority.
        """
        return _read_ack(self.ack)

    def process(self, request: dict) -> int:
        with self.work_lock:
            return self._process(request)

    def _process(self, request: dict) -> int:
        token = str(request["token"])
        operation_id = str(request.get("operation_id") or "").strip()
        started = time.time()
        print(f"⟳ update request {token} — running `composer update`", flush=True)
        if self.log_file and not request_files.is_device(self.log_file):
            try:
                # Replaced, not truncated in place: a planted link is not followed.
                safe_files.atomic_write_text(self.log_file, "")
            except OSError:
                pass
        child_env = self.env.copy()
        child_env["COMPOSER_REQUEST_TOKEN"] = token
        if operation_id:
            child_env["COMPOSER_OPERATION_ID"] = operation_id
        launch_error = ""
        if not update_policy.allows(update_policy.IMAGE_UPDATE):
            # Answered like a failed run, so DjangoLux leaves maintenance and says why.
            exit_code = update_policy.REFUSED_EXIT
            launch_error = update_policy.refusal(update_policy.IMAGE_UPDATE)
            print(f"✖ {launch_error}", flush=True)
        else:
            try:
                exit_code = subprocess.run(self.child, env=child_env).returncode
            except (OSError, subprocess.SubprocessError, ValueError) as exc:
                exit_code = 127
                launch_error = f"Composer update process could not start: {exc}"
        if exit_code != 0:
            fallback_error = launch_error or f"Composer update process exited with status {exit_code}."
            if self.args.status_file:
                _publish_terminal_failure(
                    self.args.status_file,
                    token,
                    exit_code,
                    error=launch_error,
                    operation_id=operation_id,
                    since=started,
                )
            _append_terminal_failure(self.log_file, fallback_error)
        self.seen_tokens.add(token)
        _write_ack(self.ack, token, exit_code, operation_id=operation_id, recent=self.seen_tokens)
        self.last_token = token
        result = "ready" if exit_code == 0 else f"failed (exit {exit_code})"
        print(f"✔ update {token} → {result}", flush=True)
        self.maybe_check_availability(force=True)
        return exit_code
