"""The watcher itself: its files, tokens and child environment, the operations thread, and the `composer agent watch` loop."""

import os
import sys
import threading
import time
from pathlib import Path
from typing import Optional

from .. import request_files
from ..agent_protocol import redact_text
from ..service_selection import join_service_list, parse_service_list
from ..volume_files import STATE_VARIABLE, volume_of
from .scheduled_checks import (
    CHECK_POLICY_FILENAME, CHECK_REQUEST_FILENAME, DEFAULT_CHECK_INTERVAL_SECONDS, LOCAL_DIGEST_PROBE_SECONDS,
    ScheduledChecksMixin,
)
from .trigger_files import _read_ack
from .update_requests import UpdateRequestsMixin


class WatchStateMixin:
    """The watcher's state, and the thread that answers DjangoLux operations."""

    def __init__(self, args):
        self.args = args
        self.trigger = Path(args.trigger_file)
        self.ack = Path(f"{self.trigger}.ack")
        # Inline DjangoLux package updates use their own trigger beside the image
        # one, so an image deploy and a package swap can never be confused for
        # each other — they have different blast radii.
        package_trigger = getattr(args, "package_trigger_file", None)
        self.package_trigger = Path(
            package_trigger or self.trigger.with_name("package-update-request.json")
        )
        self.package_ack = Path(f"{self.package_trigger}.ack")
        self.interval = max(2.0, float(args.interval))
        self.child = [sys.executable, "-m", "composer", "update"]
        if args.dev:
            self.child.append("-d")
        if args.file:
            self.child.extend(["-f", args.file])
        self.env = os.environ.copy()
        # The secrets file's values reach this container; a post-deploy check
        # is the operator's run, never the resident updater's.
        self.env.pop("COMPOSER_POST_CHECK", None)
        if args.status_file:
            self.env["COMPOSER_STATUS_FILE"] = args.status_file
        excluded = parse_service_list(self.env.get("COMPOSER_EXCLUDE_SERVICES"))
        self_service_raw = self.env.get("COMPOSER_WATCH_SELF_SERVICE")
        self_services = (
            ["composer-updater", "composer-agent"]
            if self_service_raw is None
            else parse_service_list(self_service_raw)
        )
        for service in self_services:
            if service not in excluded:
                excluded.append(service)
        if excluded:
            self.env["COMPOSER_EXCLUDE_SERVICES"] = join_service_list(excluded)
        self.log_file = getattr(args, "log_file", None)
        if not self.log_file and args.status_file:
            self.log_file = str(Path(args.status_file).with_name("deploy-log.txt"))
        if self.log_file:
            self.env["COMPOSER_LOG_FILE"] = self.log_file
        self.check_images = list(getattr(args, "check_image", None) or [])
        self.availability_file = getattr(args, "availability_file", None)
        self.check_interval = max(
            60.0,
            float(getattr(args, "check_interval", DEFAULT_CHECK_INTERVAL_SECONDS)
                  or DEFAULT_CHECK_INTERVAL_SECONDS),
        )
        self.base_check_interval = self.check_interval
        self.availability_enabled = bool(self.check_images and self.availability_file)
        self.next_check = 0.0
        self.local_digests: dict = {}
        self.local_probe_interval = LOCAL_DIGEST_PROBE_SECONDS
        self.next_local_probe = 0.0
        image_ack = _read_ack(self.ack)
        package_ack = _read_ack(self.package_ack)
        self.last_token = str(image_ack.get("token") or "").strip() or None
        self.last_package_token = str(package_ack.get("token") or "").strip() or None
        # Every recent token, not just the last: a replayed older request runs once.
        self.seen_tokens = request_files.RecentTokens.from_ack(image_ack)
        self.seen_package_tokens = request_files.RecentTokens.from_ack(package_ack)
        # DjangoLux 1.8.0 stopped reaching PyPI from inside the container and
        # reads what we publish instead. Without this, its update tile would sit
        # at "unknown" forever. Same cadence as the image check.
        self.package_availability_file = self.package_trigger.with_name(
            "package-available.json"
        )
        self.next_package_check = 0.0
        self.package_channel = None
        self.wheel_memory = None
        self.check_policy_file = self.package_trigger.with_name(CHECK_POLICY_FILENAME)
        self.check_request = self.package_trigger.with_name(CHECK_REQUEST_FILENAME)
        self.check_request_ack = Path(f"{self.check_request}.ack")
        check_ack = _read_ack(self.check_request_ack)
        self.last_check_request_token = str(check_ack.get("token") or "").strip() or None
        self.seen_check_tokens = request_files.RecentTokens.from_ack(check_ack)
        self._ops_responder = None
        self._ops_thread: Optional[threading.Thread] = None
        # Operations run beside the loop; an update and an operation never overlap.
        self.work_lock = threading.RLock()
        self.ops_in_background = not getattr(args, "once", False)
        # The triggers live in <runtime root>/state/, and staging a wheel needs
        # the root itself (downloads/ sits beside state/).
        self.runtime_root = self.package_trigger.parent.parent
        volume_of(self.package_trigger.parent)
        self.env[STATE_VARIABLE] = os.path.abspath(self.package_trigger.parent)

    def maybe_answer_ops_request(self):
        """Start one DjangoLux Operations request, if a new one is waiting.

        It runs beside the loop: an operation can wait minutes on the executor
        (paused, or a slow `docker compose`), and check requests, the relay and
        availability keep answering meanwhile. One operation runs at a time,
        and an update waits for it (``work_lock``).
        """
        if not self.package_trigger.parent.is_dir():
            return
        if self._ops_thread is not None and self._ops_thread.is_alive():
            return
        if self._ops_responder is None:
            from ..ops import OpsResponder

            self._ops_responder = OpsResponder(self)
        if not self.ops_in_background:
            self._answer_ops()
            return
        if self._ops_responder.pending() is None:
            return
        self._ops_thread = threading.Thread(target=self._answer_ops, name="composer-ops", daemon=True)
        self._ops_thread.start()

    def _answer_ops(self):
        with self.work_lock:
            try:
                self._ops_responder.answer()
            except Exception as exc:
                # An operation must never take the watch loop down with it.
                print(f"⚠ operations request failed: {redact_text(exc)}", flush=True)


class WatchRuntime(
    ScheduledChecksMixin,
    UpdateRequestsMixin,
    WatchStateMixin,
):
    """What one `agent watch` loop knows between two passes: requests, image digests and check times."""


def run_watch(args) -> int:
    from ..app_permissions import SHARED_UMASK

    os.umask(SHARED_UMASK)
    runtime = WatchRuntime(args)
    print(
        f"👀 composer agent watch — trigger={runtime.trigger} interval={runtime.interval:g}s"
        + (
            f" · availability check every {runtime.check_interval:g}s for "
            f"{', '.join(runtime.check_images)}"
            if runtime.availability_enabled
            else ""
        ),
        flush=True,
    )

    while True:
        runtime.apply_check_policy()
        runtime.maybe_answer_check_request()
        runtime.maybe_answer_ops_request()
        runtime.maybe_check_availability()
        runtime.maybe_check_package_availability()
        request = runtime.pending_request()
        if request:
            exit_code = runtime.process(request)
            if args.once:
                return exit_code
        package_request = runtime.pending_package_request()
        if package_request:
            exit_code = runtime.process_package(package_request)
            if args.once:
                return exit_code
        elif args.once:
            return 0
        time.sleep(runtime.interval)
