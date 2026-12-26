"""Do Composer's channel, its digest lock and the resident pair agree? Reads the files and the running containers, changes nothing."""

import json
from pathlib import Path
from typing import Any, Dict

from .. import stack_lifecycle
from ..container_names import container_flags
from ..safe_files import read_stack_text
from .findings import _result, FAIL, OK, WARN

#: How a stack whose lock names a Composer from before digest pinning gets out.
PREDATES_PIN_RECOVERY = (
    "Switch with a deployer that can pin: 'docker pull debeski/composer:beta', then "
    "'COMPOSER_SELF_IMAGE=debeski/composer:beta ./start.sh check --beta -y' pins the beta channel's signed "
    "release, rewrites the lock and the block, and recreates the pair. "
    "Stay on beta until Composer 1.11.0 stable is published. See docs/updates.md, 'Releases before signing'."
)


class ComposerChannelMixin:
    """The composer-channel finding and what it reads."""

    def _check_composer_channel(self) -> Dict[str, Any]:
        """Does the wrapper's channel and digest lock agree with what the stack runs?

        Three files, changed by different operations: ``.composer-channel``
        (the operator's choice), ``.composer-image`` (the digest the last
        verified update pinned) and the generated block. A deployer on one image
        talking to an agent on another is a configuration nobody chose and
        nothing else reports.

        A project with no lock that runs its channel's tag is not a finding: a
        freshly scaffolded stack looks exactly like that, and the next Composer
        update pins it. Pinning needs the network, which `check` never uses.
        """
        from .. import channel_config, image_pin
        from ..agent_installer import composer_images_in_block

        state = channel_config.describe(".")
        lock = state["lock"]
        note = f"Composer channel: {state['channel']} ({state['image']})"
        if state["pinned"]:
            note += " — COMPOSER_SELF_IMAGE pin overrides the channel"
        if lock is None and not state["pinned"] and image_pin.lock_state(".")[0] == "unreadable":
            # Present but not a pinned reference: both wrappers and Composer read it as no lock
            # (R2-024), so the deployer runs the moving channel tag while the file looks like a pin.
            return _result(
                WARN,
                "composer-channel",
                f"{note}, but .composer-image is present and holds no pinned reference that the wrappers can "
                f"read (its first non-empty line must be debeski/composer:vX.Y.Z@sha256:…), so the deployer runs "
                f"the moving tag {state['channel_image']} instead of a verified digest.",
                fix="Run './start.sh agent update' to write the channel's verified pin, or move .composer-image "
                "into .xclude/ to follow the channel tag on purpose.",
            )
        try:
            declared = set(composer_images_in_block(self._compose_contents()))
        except Exception:
            declared = set()
        if lock is not None and image_pin.predates_signing(lock.version) and not state["pinned"]:
            return _result(
                WARN,
                "composer-channel",
                f"{note}, but Composer {lock.version} predates digest pinning: the wrapper runs it from "
                ".composer-image as the deployer, and it can neither read the pinned Composer block nor move "
                "the pin again.",
                fix=PREDATES_PIN_RECOVERY,
            )
        mismatch = self._lock_mismatch(lock) if lock is not None and not state["pinned"] else ""
        if mismatch:
            return _result(FAIL, "composer-channel", f"{note}, but {mismatch}", fix=self.LOCK_MISMATCH_FIX,
                           manual=self.LOCK_MISMATCH_FIX)
        if lock is not None and lock.prerelease and state["channel"] == channel_config.STABLE:
            return _result(
                WARN,
                "composer-channel",
                f"{note}, but the pinned Composer {lock.version} is a beta.",
                fix="Run './start.sh check --stable' to pin the stable channel's release.",
            )
        if not declared:
            return _result(OK, "composer-channel", note)
        if lock is None:
            expected = state["channel_image"]
            drifted = sorted(image for image in declared if image != expected)
            if drifted:
                return _result(
                    WARN,
                    "composer-channel",
                    f"{note}, but the generated block names {', '.join(drifted)}.{self._running_pair_note()}",
                    fix=f"Run './start.sh check --{state['channel']}' to move both together.",
                )
            return _result(
                OK,
                "composer-channel",
                f"{note}; resident pair agrees. Not pinned yet: the next Composer update pins a signed digest.",
            )
        drifted = sorted(image for image in declared if image != lock.ref)
        if drifted:
            fix = "Run './start.sh check --fix' to pin the resident pair to .composer-image."
            if state["pinned"] and image_pin.predates_signing(lock.version):
                fix = PREDATES_PIN_RECOVERY
            elif state["pinned"]:
                fix = ("Unset COMPOSER_SELF_IMAGE first: while it is set, Composer leaves the resident pair as it is. "
                       "Then run './start.sh check --fix' to pin the resident pair to .composer-image.")
            return _result(
                WARN,
                "composer-channel",
                f"{note}, but the generated block names {', '.join(drifted)}.{self._running_pair_note()}",
                fix=fix,
            )
        # The block names the pin; the containers keep the image they were created from.
        stale = sorted(
            f"{service} still runs {image}"
            for service, image in self._resident_running_images().items()
            if image and image != lock.ref
        )
        if stale:
            return _result(
                WARN,
                "composer-channel",
                f"{note}; the generated block names the pin, but {'; '.join(stale)}: the pair was not recreated "
                "since the pin moved.",
                fix=f"Run '{stack_lifecycle.APPLY_COMMAND}': it recreates composer-agent and composer-executor "
                "on the pinned image.",
            )
        return _result(OK, "composer-channel", f"{note}; resident pair pinned to Composer {lock.short}.")

    LOCK_MISMATCH_FIX = (
        "Write the lock again from a verified release ('./start.sh check --beta' or '--stable' pins the "
        "channel's signed digest), or restore .composer-image from .xclude/; nothing trusts the tag text alone."
    )

    def _pin_image_version(self, image: str) -> str:
        """The Composer release a local image carries (its manifest label, else /app/VERSION), or ""."""
        from ..version import RELEASE_MANIFEST_LABEL

        try:
            manifest = json.loads((self.image_labels(image) or {}).get(RELEASE_MANIFEST_LABEL) or "{}")
        except (ValueError, TypeError):
            manifest = {}
        version = str(manifest.get("version") or "").strip() if isinstance(manifest, dict) else ""
        if version:
            return version
        ok, out, _err = self.run_command(
            ["docker", "run", "--rm", "--pull", "never", "--network", "none", *container_flags("version"),
             "--entrypoint", "cat", image, "/app/VERSION"],
            timeout=30,
        )
        return out.strip().splitlines()[0] if ok and out.strip() else ""

    def _lock_mismatch(self, lock) -> str:
        """Why the lock cannot be trusted: its tag names one release and its digest is another. "" when they agree
        or the image is not on this host (then nothing can be read)."""
        from ..versions import try_parse

        actual = self._pin_image_version(lock.ref)
        if not actual or try_parse(actual) == try_parse(lock.version):
            return ""
        return (
            f".composer-image names Composer {lock.version} in its tag while its digest is Composer {actual} "
            f"({lock.ref}): the tag and the digest disagree, so the pin is not what it says."
        )

    def _running_pair_note(self) -> str:
        """What the resident pair's containers run now, which the block does not say."""
        running = self._resident_running_images()
        if not running:
            return " The resident pair is not running."
        version = self._resident_agent_version()
        shown = "; ".join(f"{service} runs {image}" for service, image in sorted(running.items()))
        return f" Running now: {shown}" + (f" (Composer {version})." if version else ".")

    def _resident_running_images(self) -> Dict[str, str]:
        """``{service: image}``: the reference each running resident container was created from.

        Empty when Docker cannot say, so `check` reports the block alone.
        """
        try:
            ok, rows, _detail = self.get_compose_ps_entries()
        except Exception:
            return {}
        return {
            str(row.get("Service")): str(row.get("Image") or "")
            for row in (rows if ok else [])
            if isinstance(row, dict) and row.get("Service") in stack_lifecycle.RESIDENT_SERVICES
            and str(row.get("State") or "").lower() == "running"
        }

    def _compose_contents(self) -> str:
        for candidate in (self.compose_file, "compose.yml", "docker-compose.yml"):
            if not candidate:
                continue
            path = Path(candidate)
            if path.is_file():
                return read_stack_text(path)
        return ""
