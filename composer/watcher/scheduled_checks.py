"""The recurring checks: the interval DjangoLux publishes, its check-now request, and the image and package availability refresh."""

import threading
import time
from pathlib import Path
from typing import Optional

from .. import request_files
from ..agent_protocol import redact_text
from . import availability
from .availability import write_availability
from .trigger_files import _write_ack

# How often the watched images' local digests are polled between scheduled
# registry checks, so an update deployed elsewhere clears promptly.
LOCAL_DIGEST_PROBE_SECONDS = 30.0
# Registry and PyPI check cadence when neither --check-interval nor DjangoLux's
# published check policy says otherwise.
DEFAULT_CHECK_INTERVAL_SECONDS = 900.0
# DjangoLux 1.9.0+ publishes the administrator's interval here, and asks for an
# immediate check through the request file; both sit beside the package trigger.
CHECK_POLICY_FILENAME = "check-policy.json"
CHECK_REQUEST_FILENAME = "check-request.json"


def _read_check_policy_seconds(path: Path) -> Optional[float]:
    """The interval DjangoLux published, or None when absent or unusable."""
    data = request_files.read_json(path)
    if not isinstance(data, dict) or data.get("schema_version") != 1:
        return None
    seconds = data.get("interval_seconds")
    if type(seconds) is not int or not 0 < seconds <= threading.TIMEOUT_MAX:
        return None
    return float(seconds)


class ScheduledChecksMixin:
    """Refreshes the availability documents on the cadence DjangoLux asks for."""

    def apply_check_policy(self):
        """Follow the interval DjangoLux publishes; --check-interval is the fallback.

        A shorter interval takes effect now rather than after the check already
        scheduled under the old one.
        """
        published = _read_check_policy_seconds(self.check_policy_file)
        interval = max(60.0, published) if published else self.base_check_interval
        if interval == self.check_interval:
            return
        self.check_interval = interval
        latest = time.monotonic() + interval
        self.next_check = min(self.next_check, latest)
        self.next_package_check = min(self.next_package_check, latest)

    def maybe_answer_check_request(self):
        """Re-check images and packages now when DjangoLux asks, then acknowledge."""
        token = request_files.document_token(request_files.read_object(self.check_request))
        if not token or token in self.seen_check_tokens:
            return
        self.maybe_check_availability(force=True)
        # Somebody asked: download and verify again, also when nothing changed.
        self.wheel_memory = None
        self.maybe_check_package_availability(force=True)
        self.seen_check_tokens.add(token)
        _write_ack(self.check_request_ack, token, 0, recent=self.seen_check_tokens)
        self.last_check_request_token = token

    def maybe_check_availability(self, force=False):
        if not self.availability_enabled:
            return
        due = force or time.monotonic() >= self.next_check
        if not due:
            due = self.local_image_changed()
        if due:
            payload = write_availability(self.availability_file, self.check_images, self.local_digests)
            self.record_local_digests(payload)
            self.next_check = time.monotonic() + self.check_interval

    def maybe_check_package_availability(self, force=False):
        """Publish what DjangoLux release is installable, on the check cadence.

        Failures are published as reports (see `build_availability_payload`), so
        the only reason to skip is a volume that is not there — a stack whose
        DjangoLux does not use the runtime volume at all.
        """
        from ..dlux_channel import read_policy

        state_dir = self.package_trigger.parent
        if not state_dir.is_dir():
            return
        # An opt-in or opt-out must not wait out the interval: the report on
        # disk was resolved for the previous channel.
        channel = read_policy(state_dir)[0]
        due = force or channel != self.package_channel or time.monotonic() >= self.next_package_check
        if not due:
            return
        self.next_package_check = time.monotonic() + self.check_interval
        self.package_channel = channel
        try:
            from ..dlux_package_cli import build_availability_payload, resident_baked_probe, write_availability
            from ..dlux_release_source import WheelMemory

            if self.wheel_memory is None:
                self.wheel_memory = WheelMemory()
            payload = build_availability_payload(
                state_dir=state_dir, baked=resident_baked_probe(), memory=self.wheel_memory,
            )
            write_availability(None, payload, self.package_availability_file)
        except Exception as exc:
            # Publication is best-effort; it must never take the watch loop down.
            print(f"⚠ package availability check failed: {redact_text(exc)}", flush=True)

    def record_local_digests(self, payload: Optional[dict]):
        for entry in (payload or {}).get("images") or []:
            image = entry.get("image")
            digest = entry.get("local_digest")
            if image and digest:
                self.local_digests[image] = digest
            elif image and entry.get("local_unknown"):
                self.local_digests[image] = ""  # the first readable digest is a change

    def local_image_changed(self) -> bool:
        """Did a watched image move under us since the last availability check?

        An update deployed by anything other than this loop — the deployer CLI
        (`composer update` from the project root), the executor in the hardened
        topology, a manual `docker compose pull` — leaves the published document
        advertising an update that is already installed until the next scheduled
        check (15 minutes by default). Polling the local digest turns that into a
        few seconds. An unreadable digest is *unknown*, never a change: a
        transient Docker error must not trigger a re-publish.
        """
        now = time.monotonic()
        if now < self.next_local_probe:
            return False
        self.next_local_probe = now + self.local_probe_interval
        for image in self.check_images:
            known = self.local_digests.get(image)
            if known is None:
                continue
            try:
                current = availability._local_repo_digest(image)
            except availability.LocalImageUnknown:
                continue
            if current and current != known:
                return True
        return False
