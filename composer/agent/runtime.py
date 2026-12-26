"""The agent itself: its start-up state, the order of one tick, the main loop and the `composer agent run` entry point."""

import os
import sys
import threading
from pathlib import Path
from typing import Optional

from ..agent_protocol import ProtocolError, redact_text, validate_command
from ..agent_store import AgentStore
from ..app_permissions import share_runtime_dirs, SHARED_UMASK
from ..control_client import ControlPlaneError
from ..dlux_runtime import folders_again
from ..version import read_composer_version
from ..volume_files import volume_folder, volume_of, volume_root
from ..watcher import WatchRuntime
from .bridge import BridgeMixin
from .control_plane import ControlPlaneMixin
from .local_updates import LocalUpdatesMixin
from .pairing import PairingMixin
from .publishing import PublishingMixin
from .relay_thread import RelayThreadMixin
from .remote_commands import RemoteCommandsMixin


class AgentLoopMixin:
    """Start-up state, one tick and the main loop."""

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


class ComposerAgent(
    PairingMixin,
    ControlPlaneMixin,
    BridgeMixin,
    PublishingMixin,
    RemoteCommandsMixin,
    LocalUpdatesMixin,
    RelayThreadMixin,
    AgentLoopMixin,
):
    """The resident agent: enrolled with the control plane, publishing this stack's state and carrying out its requests."""


def run_agent(args) -> int:
    os.umask(SHARED_UMASK)
    try:
        return ComposerAgent(args).run()
    except (OSError, ValueError) as exc:
        print(f"✖ composer agent: {redact_text(exc)}", file=sys.stderr)
        return 2
