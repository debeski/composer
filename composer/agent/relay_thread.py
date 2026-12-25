"""The egress relay inside the agent: created on first use and served from its own thread, so no check or update holds it."""

import os
import threading
from pathlib import Path


class RelayThreadMixin:
    """Answers relay requests, inline for --once and from a thread otherwise."""

    def process_relay(self):
        """Answer egress-relay requests. A stack with no runtime volume has nothing to answer."""
        state_dir = Path(self.args.trigger_file).parent
        if not state_dir.is_dir():
            return
        if self._relay is None:
            from ..relay import RelayResponder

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
