"""The traffic with the control plane: the long-poll thread that fetches commands, and the outbox that replays events until they are accepted."""

import random
import threading
import time

from ..agent_protocol import ProtocolError, redact_text, utc_now, validate_command
from ..control_client import ControlPlaneError


class ControlPlaneMixin:
    """Polls for commands and flushes the durable outbox, both with backoff."""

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
