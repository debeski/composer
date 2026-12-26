"""Updates DjangoLux asks for on the runtime volume: running or observing the image update, staging an inline release for the executor, and reporting the outcome."""

import uuid

from .. import request_files
from ..agent_protocol import redact_text, utc_now


class LocalUpdatesMixin:
    """Runs, delegates or observes the updates requested through the trigger files."""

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
        from .. import executor_client
        from ..dlux_package_stage import stage_release
        from ..package_report import PackageReport

        operation = operation_id or str(uuid.uuid4())
        if mode == "rollback":
            # A rollback restores a release already on the volume: no network,
            # nothing to stage, nothing to hand over but the request itself.
            return executor_client.run_operation("dlux_package_rollback", {}, operation)
        report = PackageReport(self.args.status_file, token=token, operation_id=operation)
        report.step("downloading", f"Downloading and verifying DjangoLux {version}".strip())

        def waiting(message):
            print(f"⟳ {message}", flush=True)
            report.waiting(message)

        try:
            staged = stage_release(self.watch.runtime_root, version, say=waiting)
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
        from .. import executor_client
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
