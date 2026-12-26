"""Moves the resident pair: to the existing lock (check --fix) or to another channel's signed release (check --beta, --stable)."""

import os
from typing import Any, Dict, List

from .. import confirmation, stack_files
from .composer_channel import PREDATES_PIN_RECOVERY
from .findings import _result, FAIL, OK, WARN


class ComposerSwitchMixin:
    """The composer-pin repair and the channel switch."""

    def _requested_channel(self, args) -> str:
        if getattr(args, "beta", False):
            return "beta"
        if getattr(args, "stable", False):
            return "stable"
        return ""

    def _fix_composer_pin(self, args) -> List[Dict[str, Any]]:
        """Pin the resident pair to the existing lock. Offline: never resolves a new one."""
        from ..agent_installer import AgentInstallError, pin_composer_image
        from ..image_pin import predates_signing, read_lock

        lock = read_lock(".")
        if lock is None or os.environ.get("COMPOSER_SELF_IMAGE", "").strip():
            return []
        if stack_files.in_repository("."):
            # The next start points the block at the pin (restore_resident_pin).
            return []
        if predates_signing(lock.version):
            return [_result(
                WARN, "fix:composer-pin",
                f"The resident pair was not pinned to {lock.ref}: Composer {lock.version} predates digest "
                "pinning and could not manage the pin from there. The project is unchanged.",
                fix=PREDATES_PIN_RECOVERY,
            )]
        mismatch = self._lock_mismatch(lock)
        try:
            preview = pin_composer_image(".", pin=lock, compose_file=args.file or "", apply=False)
        except AgentInstallError as exc:
            return [_result(FAIL, "fix:composer-pin", str(exc))]
        if not preview.get("files"):
            # Nothing to pin; a lock that names two releases is the composer-channel finding.
            return []
        if mismatch:
            return [_result(
                FAIL, "fix:composer-pin",
                f"The resident pair was not pinned: {mismatch} Its lines in the Compose file are unchanged.",
                manual=self.LOCK_MISMATCH_FIX,
            )]
        if not confirmation.confirm(
            f"Pin the resident Composer pair to {lock.ref}",
            [
                "The generated block's debeski/composer lines are rewritten; the original is kept under .xclude/.",
                "composer-agent and composer-executor are then recreated on that image (an Operations panel "
                "apply leaves them to './start.sh' on the server).",
            ],
            assume_yes=args.yes,
        ):
            return [_result(WARN, "fix:composer-pin", "Pinning the resident pair declined.")]
        if getattr(self, "_capture_lifecycle", False) and not getattr(self, "_fix_confirmed", False):
            self._fix_confirmed = True
            self._fix_baseline = self._lifecycle_baseline()
        try:
            outcome = pin_composer_image(".", pin=lock, compose_file=args.file or "", apply=True)
        except AgentInstallError as exc:
            return [_result(FAIL, "fix:composer-pin", str(exc))]
        return [_result(OK, "fix:composer-pin", f"Resident pair pinned to Composer {lock.short}.")]

    def _switch_channel(self, args, channel: str) -> List[Dict[str, Any]]:
        """Apply a requested channel change, or explain why it did not happen."""
        from .. import image_pin
        from ..agent_installer import AgentInstallError, switch_composer_channel
        from ..channel_config import image_for_channel

        image = image_for_channel(channel)
        # A switch is the operator moving channels on purpose, so it may go to an
        # older release (beta -> stable). It is still a verified one.
        current = image_pin.read_lock(".")
        if current is not None and self._lock_mismatch(current):
            # Its tag may name the channel's release, and that would keep it.
            current = None
        try:
            resolution = image_pin.resolve(
                channel,
                current=current,
                running=self.composer_version,
                allow_downgrade=True,
                allow_unverified=bool(getattr(args, "allow_unverified_composer", False))
                or image_pin.allow_unverified_from_env(),
            )
        except image_pin.PinError as exc:
            if exc.way_out:
                fix = exc.way_out
            elif exc.unavailable:
                fix = "Retry when GitHub and Docker Hub are reachable, or pass --allow-unverified-composer to pin the registry digest."
            else:
                fix = "No flag overrides a signature or statement that does not match; report it."
            return [_result(
                FAIL,
                "composer-channel-switch",
                f"The {channel} channel's Composer release could not be pinned: {exc} The project is unchanged.",
                fix=fix,
            )]
        pin = resolution.pin
        image = pin.ref
        try:
            preview = switch_composer_channel(
                ".", channel=channel, compose_file=args.file or "", apply=False, pin=pin,
            )
        except AgentInstallError as exc:
            return [_result(FAIL, "composer-channel-switch", str(exc))]

        if not confirmation.confirm(
            f"Switch this project to the {channel} Composer channel ({image})",
            [
                "The wrapper and the resident agent/executor pair both move.",
                "Running containers are recreated on the new image.",
            ],
            assume_yes=args.yes,
        ):
            return [_result(WARN, "composer-channel-switch", "Channel switch declined.")]

        # What runs before the write, so the lifecycle step recreates what the switch changed.
        baseline = self._lifecycle_baseline() if preview.get("files") else None
        try:
            outcome = switch_composer_channel(
                ".", channel=channel, compose_file=args.file or "", apply=True, pin=pin,
            )
        except AgentInstallError as exc:
            return [_result(FAIL, "composer-channel-switch", str(exc))]

        if not outcome.get("applied") and not outcome.get("channel_file"):
            return [_result(
                FAIL,
                "composer-channel-switch",
                f"The switch to {channel} did not complete; the project is unchanged.",
            )]
        detail = f"Composer channel set to {channel} ({image})."
        if not preview.get("files"):
            detail += " The generated block already named that image."
        if resolution.note and not pin.verified:
            entries = [_result(WARN, "composer-channel-switch", f"{detail} {resolution.note}")]
        else:
            entries = [_result(OK, "composer-channel-switch", detail)]
        if preview.get("files"):
            # As `check --fix` does: the pair is recreated on the new pin, or, from
            # the Operations panel, recorded as pending for './start.sh'.
            entries.extend(self._finish_fix(args, baseline))
        return entries
