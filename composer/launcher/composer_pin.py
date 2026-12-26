"""Moves Composer itself: update self pins and pulls the deployer, agent update pins the resident pair, and a deploy puts the pin back when a shipped file moved it."""

import os
import sys
from typing import Dict, Tuple

from ..cli import parse_update_self_args
from ..container_names import container_flags

DEFAULT_SELF_IMAGE = "debeski/composer:latest"


class ComposerPinMixin:
    """Resolves, reports and restores the signed Composer pin."""

    @staticmethod
    def note_repository_pin() -> None:
        """After a pin moved on a server whose stack files come from the repository."""
        from .. import stack_files

        if stack_files.in_repository("."):
            print(f"⚠ This lasts until the next deploy: {stack_files.NEXT_DEPLOY}.")

    def handle_update_self(self, argv):
        from .. import image_pin
        from ..agent_installer import AgentInstallError
        from ..channel_config import resolve_self_image

        args = parse_update_self_args(argv)
        print(f"Current Composer version: {self.composer_version}")
        if not os.environ.get("COMPOSER_SELF_IMAGE", "").strip():
            try:
                resolution, outcome = image_pin.update_pin(
                    ".",
                    allow_downgrade=args.allow_downgrade,
                    allow_unverified=args.allow_unverified_composer,
                )
            except (image_pin.PinError, AgentInstallError) as exc:
                print(f"✖ Composer was not updated: {exc}", file=sys.stderr)
                sys.exit(1)
            self.report_pin(resolution, outcome)
            if self.pin_moved(resolution, outcome):
                self.note_repository_pin()
            if not self.pin_moved(resolution, outcome):
                # Before the first pin the deployer image is the channel tag, and
                # pulling it could move the deployer backwards.
                if not args.pin:
                    print("Nothing to update: the deployer keeps the image it has.")
                return
        if args.pin:
            return
        image = resolve_self_image()
        print(f"Pulling {image}...")
        self.pull_progress.reset()
        self.last_progress_text = ""
        ok, out, err = self.run_command_streaming(
            ["docker", "pull", image],
            progress_callback=lambda line: self.emit_pull_progress("Pull", line),
        )
        self.finish_progress_line()
        if not ok:
            print(f"✖ Failed to pull {image}\n{self.summarize_output(out)}", file=sys.stderr)
            sys.exit(1)
        ok, out, err = self.run_command(
            ["docker", "run", "--rm", *container_flags("version"), "--entrypoint", "cat", image, "/app/VERSION"],
            timeout=30,
        )
        if not ok:
            print(
                f"✖ Pulled {image}, but could not read its version: {err or out}",
                file=sys.stderr,
            )
            sys.exit(1)
        print(f"Installed Composer version: {out.strip()}")
        print("The updated deployer runs from the next command.")

    @staticmethod
    def report_pin(resolution, outcome) -> None:
        pin = resolution.pin
        if resolution.note:
            print(("⚠ " if pin is not None and not pin.verified else "") + resolution.note)
        if resolution.changed:
            source = "signed release" if pin.verified else "UNVERIFIED registry digest"
            print(f"🔒 Composer pinned to {pin.ref} ({source}).")
        if outcome.get("files"):
            print(f"   The resident pair now runs it from its next recreate ({', '.join(outcome['files'])}).")

    @staticmethod
    def pin_moved(resolution, outcome) -> bool:
        """Did resolving the pin change what the deployment runs (the lock or the block)?"""
        return bool(resolution.changed or outcome.get("files") or outcome.get("lock_changed"))

    def pin_resident_pair(self) -> Tuple[bool, bool, str]:
        """`agent update`: ``(ok, moved, detail)``. Moves the lock and the block to the channel's signed release.

        The pair is pulled and recreated only when ``moved``: the pin moved, or
        the containers still run an older Composer than the pin the block names
        (`update self` moves the pin and recreates nothing). When the resolution
        keeps (nothing newer, an unreadable channel, a release not verifiable
        yet), the block may still name the moving channel tag, and following it
        could move the pair backwards, so nothing is pulled or recreated.
        """
        from .. import image_pin
        from ..agent_installer import AgentInstallError

        options = self.pin_resident or {}
        if os.environ.get("COMPOSER_SELF_IMAGE", "").strip():
            return True, True, ""
        try:
            resolution, outcome = image_pin.update_pin(
                ".",
                compose_file=self.compose_file or "",
                allow_downgrade=options.get("allow_downgrade", False),
                allow_unverified=options.get("allow_unverified", False),
            )
        except (image_pin.PinError, AgentInstallError) as exc:
            return False, False, f"The resident Composer pair was not updated: {exc}"
        except OSError as exc:
            where = exc.filename or "the project folder"
            return False, False, (
                f"The resident Composer pair was not updated: Composer could not write {where} "
                f"({exc.strerror or exc}). Run './start.sh agent update' as the user that owns the project "
                "folder, or give that user write access to it; nothing was pulled or recreated."
            )
        self.report_pin(resolution, outcome)
        if self.pin_moved(resolution, outcome):
            self.note_repository_pin()
            return True, True, ""
        if self.resident_pair_behind(resolution.pin):
            return True, True, ""
        return True, False, "Nothing to update: the resident pair was not pulled or recreated."

    def resident_pair_behind(self, pin) -> bool:
        """Does a running resident stay on an older Composer than ``pin``, which its block names?

        Never true for a newer resident, a stopped pair, a block that names
        something else, or a pin whose digest is another release than its tag.
        """
        from .. import image_pin
        from ..stack_lifecycle import RESIDENT_SERVICES, images, join
        from ..versions import try_parse

        if pin is None or image_pin.predates_signing(pin.version):
            return False
        defined = images(self.compose_config_json())
        ok, rows, _ = self.get_compose_ps_entries()
        containers = {
            str(row.get("Service") or ""): str(row.get("ID") or "")
            for row in (rows if ok else [])
            if str(row.get("State") or "").lower() == "running" and row.get("ID")
        }
        services = [name for name in RESIDENT_SERVICES if defined.get(name) == pin.ref and containers.get(name)]
        if not services:
            return False
        pinned = self._local_image_id(pin.ref)
        versions: Dict[str, str] = {}
        behind = []
        for name in services:
            found, out, _ = self.run_command(
                ["docker", "inspect", "--format", "{{.Image}}", containers[name]], timeout=15)
            image = out.strip() if found else ""
            if not image or image == pinned:
                continue
            if image not in versions:
                versions[image] = self._composer_image_version(image)
            running = try_parse(versions[image])
            if running is not None and running < try_parse(pin.version):
                behind.append((name, versions[image]))
        if not behind:
            return False
        mismatch = self._lock_mismatch(pin) if pinned else ""
        if mismatch:
            print(f"⚠ The resident pair was not moved: {mismatch} Run './start.sh check' for the way out.")
            return False
        self.resident_image_ready = bool(pinned)
        print(f"{join([name for name, _ in behind])} still run{'s' if len(behind) == 1 else ''} Composer "
              f"{behind[0][1]}: recreating the resident pair on the pinned {pin.version}.")
        return True

    def restore_resident_pin(self) -> str:
        """Point the generated block back at ``.composer-image`` when a shipped file moved it (E26).

        A deploy that writes the project's ``compose.yml`` from a repository
        (Eldorado's ``deploy-prod``) brings back the block's channel tag, and
        ``up`` would recreate the resident pair on it. The pin is the image the
        last verified update chose, so it is restored offline, without asking,
        before anything is pulled or recreated: the same rewrite as
        `check --fix`, the original kept under ``.xclude/``. A pin that cannot be
        trusted (it predates signing, or its tag and digest disagree) is left to
        `check`. Returns the note added to the deploy warnings, or "".
        """
        from .. import image_pin
        from ..agent_installer import AgentInstallError, composer_images_in_block, pin_composer_image

        if os.environ.get("COMPOSER_SELF_IMAGE", "").strip():
            return ""
        lock = image_pin.read_lock(".")
        if lock is None or image_pin.predates_signing(lock.version):
            return ""
        declared = composer_images_in_block(self._compose_contents() or "")
        if not declared or all(image == lock.ref for image in declared):
            return ""
        mismatch = self._lock_mismatch(lock)
        if mismatch:
            note = (f"The resident pair's block names {', '.join(sorted(set(declared)))}, and it was not pinned "
                    f"back: {mismatch} Run './start.sh check' for the way out.")
            self._leave_out([], note)
            return note
        try:
            pin_composer_image(".", pin=lock, compose_file=self.compose_file or "", apply=True)
        except AgentInstallError as exc:
            note = f"The resident pair was not pinned back to {lock.ref}: {exc}"
            self._leave_out([], note)
            return note
        note = (f"The resident pair's block named {', '.join(sorted(set(declared)))}; pinned back to Composer "
                f"{lock.short} from .composer-image (the original is under .xclude/).")
        self._leave_out([], note)
        return note
