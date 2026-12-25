"""What `check --fix` would change in the services a stack has and how they start. Reads only: every question is a dry run."""

import os
from typing import Any, Dict, List, Tuple

from .. import agent_installer, stack_layout
from ..stack_cleanup import StackCleanupError
from .dlux_release import DLUX_COMPOSER_UPDATER_MIN
from .findings import _result, WARN


class LayoutPlanMixin:
    def _plan_resident_block(self, args) -> Dict[str, bool]:
        """The composer-agent and composer-executor pair: missing its other half, or in an older form."""
        legacy = "composer-updater" in set(self.services) and "composer-agent" not in set(self.services)
        needs_hardening = (
            "composer-agent" in set(self.services) and "composer-executor" not in set(self.services)
        )
        # Already-hardened stacks are not caught by legacy/needs_hardening, so
        # targeted agent-block repairs would otherwise be skipped. A dry-run
        # reports a file change only when something must be normalized.
        needs_agent_block_migration = False
        if "composer-executor" in set(self.services):
            try:
                needs_agent_block_migration = bool(
                    agent_installer.enable_executor(".", compose_file=args.file or "", apply=False).get("files")
                )
            except Exception:
                needs_agent_block_migration = False
        return {
            "legacy": legacy, "needs_hardening": needs_hardening,
            "needs_agent_block_migration": needs_agent_block_migration,
        }

    def _plan_updater_runtime(self, args) -> Tuple[bool, str]:
        """Whether the local tools/ runtime can be replaced now, and if not, why."""
        # Older DjangoLux scaffolds may still import the local tools supervisor
        # or bind-mount ./tools into /app/tools. Detect it from the compose (a
        # dry-run reports a file change), then gate on the dlux version the IMAGE
        # actually ships — the only authoritative signal on a pulled deployment,
        # which has no requirements.txt.
        needs_updater_migration = False
        updater_migration_blocked = ""
        if self.services:
            try:
                legacy_present = bool(
                    agent_installer.migrate_dlux_updater(".", compose_file=args.file or "", apply=False).get("files")
                )
            except Exception:
                legacy_present = False
            if legacy_present:
                try:
                    required = agent_installer.dlux_runtime_migration_floor(".", compose_file=args.file or "")
                except Exception as exc:
                    updater_migration_blocked = (
                        f"Compose still references the local tools runtime, but Composer could "
                        f"not classify the required packaged module floor: {exc}"
                    )
                else:
                    runtime = self._dlux_runtime_version()
                    if runtime is not None and runtime >= required:
                        needs_updater_migration = True
                    else:
                        got = agent_installer.version_text(runtime) if runtime else "unknown"
                        minimum = agent_installer.version_text(required)
                        updater_migration_blocked = (
                            f"Compose still references the local tools runtime, but the project image ships dlux "
                            f"{got} (needs >= {minimum} for the packaged runtime). Update the project "
                            "image, then re-run './start.sh check --fix'."
                        )
        return needs_updater_migration, updater_migration_blocked

    def _plan_install(self, args) -> bool:
        # DjangoLux 1.8.0 hands inline updates to Composer, so a Composer service
        # is part of a DjangoLux deployment, not just the deploying machine. A
        # stack with none gets the hardened trio installed.
        needs_install = False
        if not (set(self.services) & {"composer-agent", "composer-executor", "composer-updater"}):
            try:
                needs_install = bool(
                    agent_installer.install_composer_stack(".", compose_file=args.file or "", apply=False).get("files")
                )
            except Exception:
                needs_install = False
        return needs_install

    def _plan_init_containers(self, args) -> Tuple[str, bool, str]:
        """The service that gets the init containers, whether dlux-updater can retire into it now, and if not, why."""
        # Retire dlux-updater into Compose init containers on worker, or on celery
        # before stack schema 5 (the worker step below then moves them). Gated
        # on the dlux the IMAGE ships: on an older release that service still owns
        # the update path, and on Compose older than 5.3.0 `pre_start` is
        # silently ignored, which would leave the stack unmigrated on boot.

        init_host = agent_installer.init_container_host(set(self.services))
        needs_init_containers = False
        init_containers_blocked = ""
        if "dlux-updater" in set(self.services):
            compose_ok, compose_out, _ = self.run_command(
                ["docker", "compose", "version", "--short"], timeout=10)
            compose_version = self._parse_compose_version(compose_out) if compose_ok else None
            runtime = self._dlux_runtime_version()
            minimum = agent_installer.version_text(DLUX_COMPOSER_UPDATER_MIN)
            if compose_version is None or compose_version < self.COMPOSE_INIT_CONTAINER_MIN:
                init_containers_blocked = (
                    "'dlux-updater' can be retired into Compose init containers, but this "
                    f"host's Docker Compose is older than "
                    f"{agent_installer.version_text(self.COMPOSE_INIT_CONTAINER_MIN)} (it would ignore "
                    "the pre_start steps and boot unmigrated). Upgrade the Compose plugin, "
                    "then re-run './start.sh check --fix'."
                )
            elif runtime is None or runtime < DLUX_COMPOSER_UPDATER_MIN:
                got = agent_installer.version_text(runtime) if runtime else "unknown"
                init_containers_blocked = (
                    f"'dlux-updater' still owns the update path for DjangoLux {got}; it is "
                    f"retired once the image ships {minimum} or newer."
                )
            else:
                try:
                    needs_init_containers = bool(
                        agent_installer.migrate_dlux_init_containers(
                            ".", compose_file=args.file or "", apply=False).get("files"))
                except Exception as exc:
                    init_containers_blocked = f"Cannot retire 'dlux-updater': {exc}"
        return init_host, needs_init_containers, init_containers_blocked

    def _plan_dev_override(self, args, init_containers_blocked: str) -> Tuple[Dict[str, Any], str]:
        """The compose.dev.yml part of the plan, and why it waits, if it does."""
        needs_dev_override_migration = False
        dev_override_blocked = ""
        dev_override_file = ""
        base_compose_file = ""
        if getattr(args, "dev", False):
            for file in self.active_compose_files:
                if os.path.basename(file) == "compose.dev.yml":
                    dev_override_file = file
                elif not base_compose_file:
                    base_compose_file = file
            if dev_override_file:
                try:
                    dev_change = bool(
                        agent_installer.migrate_dlux_dev_override(
                            ".",
                            compose_file=dev_override_file,
                            base_file=base_compose_file or "compose.yml",
                            apply=False,
                        ).get("files")
                    )
                except Exception as exc:
                    dev_override_blocked = f"Cannot normalize compose.dev.yml: {exc}"
                else:
                    if dev_change and init_containers_blocked:
                        dev_override_blocked = (
                            "compose.dev.yml still carries updater-era overrides, but "
                            "the base dlux-updater retirement is blocked: "
                            + init_containers_blocked
                        )
                    else:
                        needs_dev_override_migration = dev_change
        return {
            "needs_dev_override_migration": needs_dev_override_migration,
            "dev_override_file": dev_override_file, "base_compose_file": base_compose_file,
        }, dev_override_blocked

    def _plan_labels(self, args) -> Dict[str, bool]:
        # A native Compose post_start hook creates two runners. Existing DLUX
        # updater projects can also be missing both the native hook and label,
        # which creates zero runners. The guarded transform repairs either form.
        needs_post_start_migration = False
        try:
            needs_post_start_migration = bool(
                agent_installer.enable_post_start_label(".", compose_file=args.file or "", apply=False).get("files")
            )
        except Exception:
            needs_post_start_migration = False
        needs_restart_labels = False
        try:
            needs_restart_labels = bool(
                agent_installer.normalize_restart_labels(".", compose_file=args.file or "", apply=False).get("files")
            )
        except Exception:
            needs_restart_labels = False
        return {"needs_post_start_migration": needs_post_start_migration, "needs_restart_labels": needs_restart_labels}

    def _plan_celery(self, needs_worker: str) -> bool:
        # celery in a project image without Celery crash-loops for good once
        # worker runs DjangoLux's tasks: removed after the worker step below.
        services_now = set(self.services)
        retire_celery = bool(
            "celery" in services_now
            and ("worker" in services_now or needs_worker == "add")
            and self._celery_unusable()
        )
        return retire_celery

    def _plan_stamps(self, needs_worker: str, fixes: List[Dict[str, Any]]) -> Tuple[Dict[str, Any], str]:
        """The stamps to bring together, and ``needs_worker`` again: an invalid stamp holds both."""
        try:
            stamp_repair = stack_layout.preview(".", self._maintenance_compose_files())
        except (OSError, ValueError, StackCleanupError) as exc:
            stamp_repair = {"files": [], "notes": [f"Cannot plan the stack schema stamp repair: {exc}"], "schema": None}
        if stamp_repair["notes"] and not stamp_repair["files"]:
            fixes.append(_result(WARN, "stack-schema", " ".join(stamp_repair["notes"])))
        if getattr(self, "_invalid_compose_stamp", None) and (needs_worker or stamp_repair["files"]):
            fixes.append(_result(
                WARN, "task-worker",
                "The schema 5 step and the restamp wait until DLUX_STACK_SCHEMA in the Compose file is a stack "
                "schema number (see stack-schema); nothing was added or restamped.",
            ))
            needs_worker, stamp_repair = "", dict(stamp_repair, files=[])
        return stamp_repair, needs_worker
