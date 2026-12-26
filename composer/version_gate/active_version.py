"""Refuses an image older than the version that is active here, unless the deployment keeps its own newer release."""

import json
import os
from typing import List, Optional, Tuple

from .. import safe_files
from .image_needs import DEFAULT_VERSION_LABEL

DEFAULT_ACTIVE_VERSION_KEY = "version"

# A DjangoLux deployment can answer what an older target image actually does to
# the release it is running. Opt-in: without the command the gate is unchanged.
DEFAULT_RUNTIME_GATE_SERVICE = "web"
RUNTIME_GATE_COMMAND = ["python", "manage.py", "dlux_image_gate"]


class ActiveVersionGateMixin:
    """Preflight guard for deploy update flows (``-u``)."""

    def read_active_version(self) -> Optional[str]:
        """Read the deployment's active version from the configured JSON file
        and key (e.g. the dlux runtime ``active.json`` → ``version``)."""
        path = getattr(self, "active_version_file", None)
        if not path:
            return None
        try:
            payload = json.loads(safe_files.read_bounded(path))
        except (OSError, ValueError, RecursionError):
            return None
        key = getattr(self, "active_version_key", None) or DEFAULT_ACTIVE_VERSION_KEY
        value = payload
        for part in str(key).split("."):
            if not isinstance(value, dict) or part not in value:
                return None
            value = value[part]
        version = str(value).strip()
        return version or None

    def active_version_file_present(self) -> bool:
        path = getattr(self, "active_version_file", None)
        return bool(path) and os.path.lexists(path)

    def running_image_version(self) -> Optional[str]:
        """The version label of the image the app container runs right now.

        DjangoLux reads a missing ``active.json`` as "running the release baked
        into the current image", so that label is the active version then. The
        gate runs after the pull and before the recreate, and a container keeps
        the image id it was created from, so a tag the pull just moved does not
        change the answer. None when no container exists yet.
        """
        service = getattr(self, "runtime_gate_service", None) or DEFAULT_RUNTIME_GATE_SERVICE
        ok, out, _ = self.run_docker_compose(["ps", "--all", "-q", service], timeout=15)
        containers = [line.strip() for line in (out or "").splitlines() if line.strip()] if ok else []
        # A failed `ps` is not "nothing deployed": only a clean, empty answer is.
        self._gate_no_app_container = ok and not containers
        if not containers:
            return None
        ok, out, _ = self.run_command(
            ["docker", "inspect", "--format", "{{.Image}}", containers[0]], timeout=15
        )
        image_id = (out or "").strip() if ok else ""
        return self.image_label_version(image_id) if image_id else None

    def _has_app_container(self) -> bool:
        return not getattr(self, "_gate_no_app_container", False)

    def runtime_release_verdict(self, target_label: str) -> Optional[dict]:
        """Ask the deployment what an older target image does to its active release.

        The gate blocks a downgrade because old code against a forward-migrated
        schema cannot be undone. A DjangoLux deployment can answer that
        precisely: its active release lives on the runtime volume and is what
        actually runs, so an image baking an older version does not by itself
        downgrade anything.

        Best-effort. Any failure — no such command, service down, unparseable
        output — returns None and the caller blocks exactly as it does today, so
        a deployment without the command is unaffected.
        """
        service = (
            getattr(self, "runtime_gate_service", None) or DEFAULT_RUNTIME_GATE_SERVICE
        )
        ok, out, _ = self.run_docker_compose(
            ["exec", "-T", service]
            + RUNTIME_GATE_COMMAND
            + ["--baked-dlux-version", str(target_label or "")],
            timeout=30,
        )
        if not ok:
            return None
        text = out or ""
        # The command prints JSON; compose may prepend its own noise.
        start, end = text.find("{"), text.rfind("}")
        if start < 0 or end <= start:
            return None
        try:
            verdict = json.loads(text[start : end + 1])
        except ValueError:
            return None
        return verdict if isinstance(verdict, dict) else None

    def preflight_version_gate(self) -> Tuple[bool, str]:
        """Returns (ok, message). ``ok`` False means block the recreate.

        Records ``gate_active_version``/``gate_target_version``/``gate_images``
        for the status file. The stack gate runs first: it refuses where the
        version gate is configured and only warns elsewhere. Passes when the gate
        is disabled; a target image without a readable version label blocks
        unless ``--force`` is set.
        """
        stack_ok, stack_message = self.preflight_stack_gate()
        if not stack_ok:
            return False, stack_message
        if not self.gate_enabled():
            return True, ""

        active_raw = self.read_active_version()
        active_from = "file"
        if active_raw is None and not self.active_version_file_present():
            active_raw = self.running_image_version()
            active_from = "running image"
        self.gate_active_version = active_raw
        active = self.parse_version(active_raw)

        images = self.compose_config_images()
        self.gate_images = images

        target_versions: List[Tuple[Tuple[int, ...], str, str]] = []
        for image in images:
            label = self.image_label_version(image)
            parsed = self.parse_version(label)
            if parsed is not None:
                target_versions.append((parsed, label, image))

        if not target_versions:
            self.gate_target_version = None
            label = getattr(self, "version_label", None) or DEFAULT_VERSION_LABEL
            named = ", ".join(f"'{image}'" for image in images) or "(none resolved)"
            if getattr(self, "force", False):
                return True, (
                    f"Version gate: no target image carries a readable '{label}' label, "
                    f"but --force was given — proceeding without a version check."
                )
            return False, (
                f"Version gate: no target image carries a readable '{label}' label "
                f"(checked {named}), so Composer cannot tell whether this update is a "
                f"downgrade of the active version {active_raw or 'unknown'}.\n"
                f"   Rebuild the image with that label, or re-run with --force to "
                f"update without the version check."
            )

        # Report the lowest target version (the one that could regress).
        lowest = min(target_versions, key=lambda item: item[0])
        self.gate_target_version = lowest[1]

        if active is None:
            if active_from == "running image" and active_raw is None and not self._has_app_container():
                return True, (
                    "Version gate: nothing is deployed yet (no active.json and no app "
                    "container), so there is no version to downgrade."
                )
            if getattr(self, "force", False):
                return True, (
                    "Version gate: could not read the active version, but --force was "
                    "given — proceeding without a version check."
                )
            where = (
                f"{getattr(self, 'active_version_file', '')} is unreadable"
                if active_from == "file"
                else "there is no active.json and the running app image has no readable version label"
            )
            return False, (
                f"Version gate: {where}, so Composer cannot tell whether "
                f"{lowest[1]} ('{lowest[2]}') is a downgrade.\n"
                f"   Re-run with --force to update without the version check."
            )

        if self._version_lt(lowest[0], active):
            if getattr(self, "force", False):
                return True, (
                    f"Version gate: {lowest[1]} < active {active_raw}, but --force was "
                    f"given — proceeding."
                )
            verdict = self.runtime_release_verdict(lowest[1]) or {}
            self.gate_runtime_verdict = verdict.get("verdict") or None
            detail = str(verdict.get("reason") or "").strip()
            if self.gate_runtime_verdict == "keep":
                # Not a downgrade: the deployment keeps running its own newer
                # release off the runtime volume, whatever the image bakes.
                return True, (
                    f"Version gate: target image '{lowest[2]}' bakes {lowest[1]}, older "
                    f"than the active {active_raw}, but the deployment keeps its active "
                    f"release — proceeding."
                    + (f"\n   {detail}" if detail else "")
                )
            of = " (from the running app image)" if active_from == "running image" else ""
            message = (
                f"Version gate: target image '{lowest[2]}' is version {lowest[1]}, "
                f"OLDER than the active deployment version {active_raw}{of}. Recreating "
                f"onto it risks running old code against a forward-migrated schema.\n"
                f"   Re-run with --force to override."
            )
            if detail:
                message = f"{message}\n   {detail}"
            return False, message

        return True, ""
