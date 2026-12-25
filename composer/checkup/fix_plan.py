"""What check --fix would do on this stack, read-only: one key per repair, and which repairs are held where the stack files must not be written."""

import os
from pathlib import Path
from typing import Any, Dict, List

from .. import (
    dlux_key_env, edge, front_proxy, guidance, maintenance_migration, media_migration, proxy_cleanup, redis_persistence,
    relay_env, send_files, signin_env, stack_files, stack_layout, stack_owner, wrappers,
)
from ..agent_installer import version_text
from ..stack_cleanup import OBSOLETE_SERVICES
from .dlux_release import DLUX_COMPOSER_UPDATER_MIN
from .findings import _result, FAIL, WARN


class FixPlanMixin:
    def _fix_plan(self, args, results: List[Dict[str, Any]]) -> Dict[str, Any]:
        """What ``check --fix`` would do on this stack: each repair's flag, read-only.

        ``_maybe_fix`` lists, confirms and applies it; the Operations preview
        reads from it the services an apply would remove and recreate.
        """
        fixes: List[Dict[str, Any]] = []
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
                from ..agent_installer import enable_executor

                needs_agent_block_migration = bool(
                    enable_executor(".", compose_file=args.file or "", apply=False).get("files")
                )
            except Exception:
                needs_agent_block_migration = False
        # Older DjangoLux scaffolds may still import the local tools supervisor
        # or bind-mount ./tools into /app/tools. Detect it from the compose (a
        # dry-run reports a file change), then gate on the dlux version the IMAGE
        # actually ships — the only authoritative signal on a pulled deployment,
        # which has no requirements.txt.
        needs_updater_migration = False
        updater_migration_blocked = ""
        if self.services:
            from ..agent_installer import dlux_runtime_migration_floor, migrate_dlux_updater

            try:
                legacy_present = bool(
                    migrate_dlux_updater(".", compose_file=args.file or "", apply=False).get("files")
                )
            except Exception:
                legacy_present = False
            if legacy_present:
                try:
                    required = dlux_runtime_migration_floor(".", compose_file=args.file or "")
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
                        got = version_text(runtime) if runtime else "unknown"
                        minimum = version_text(required)
                        updater_migration_blocked = (
                            f"Compose still references the local tools runtime, but the project image ships dlux "
                            f"{got} (needs >= {minimum} for the packaged runtime). Update the project "
                            "image, then re-run './start.sh check --fix'."
                        )
        # DjangoLux 1.8.0 hands inline updates to Composer, so a Composer service
        # is part of a DjangoLux deployment, not just the deploying machine. A
        # stack with none gets the hardened trio installed.
        needs_install = False
        if not (set(self.services) & {"composer-agent", "composer-executor", "composer-updater"}):
            try:
                from ..agent_installer import install_composer_stack

                needs_install = bool(
                    install_composer_stack(".", compose_file=args.file or "", apply=False).get("files")
                )
            except Exception:
                needs_install = False
        # Retire dlux-updater into Compose init containers on worker, or on celery
        # before stack schema 5 (the worker step below then moves them). Gated
        # on the dlux the IMAGE ships: on an older release that service still owns
        # the update path, and on Compose older than 5.3.0 `pre_start` is
        # silently ignored, which would leave the stack unmigrated on boot.
        from ..agent_installer import init_container_host

        init_host = init_container_host(set(self.services))
        needs_init_containers = False
        init_containers_blocked = ""
        if "dlux-updater" in set(self.services):
            from ..agent_installer import migrate_dlux_init_containers

            compose_ok, compose_out, _ = self.run_command(
                ["docker", "compose", "version", "--short"], timeout=10)
            compose_version = self._parse_compose_version(compose_out) if compose_ok else None
            runtime = self._dlux_runtime_version()
            minimum = version_text(DLUX_COMPOSER_UPDATER_MIN)
            if compose_version is None or compose_version < self.COMPOSE_INIT_CONTAINER_MIN:
                init_containers_blocked = (
                    "'dlux-updater' can be retired into Compose init containers, but this "
                    f"host's Docker Compose is older than "
                    f"{version_text(self.COMPOSE_INIT_CONTAINER_MIN)} (it would ignore "
                    "the pre_start steps and boot unmigrated). Upgrade the Compose plugin, "
                    "then re-run './start.sh check --fix'."
                )
            elif runtime is None or runtime < DLUX_COMPOSER_UPDATER_MIN:
                got = version_text(runtime) if runtime else "unknown"
                init_containers_blocked = (
                    f"'dlux-updater' still owns the update path for DjangoLux {got}; it is "
                    f"retired once the image ships {minimum} or newer."
                )
            else:
                try:
                    needs_init_containers = bool(
                        migrate_dlux_init_containers(
                            ".", compose_file=args.file or "", apply=False).get("files"))
                except Exception as exc:
                    init_containers_blocked = f"Cannot retire 'dlux-updater': {exc}"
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
                    from ..agent_installer import migrate_dlux_dev_override

                    dev_change = bool(
                        migrate_dlux_dev_override(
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
        # A native Compose post_start hook creates two runners. Existing DLUX
        # updater projects can also be missing both the native hook and label,
        # which creates zero runners. The guarded transform repairs either form.
        needs_post_start_migration = False
        try:
            from ..agent_installer import enable_post_start_label

            needs_post_start_migration = bool(
                enable_post_start_label(".", compose_file=args.file or "", apply=False).get("files")
            )
        except Exception:
            needs_post_start_migration = False
        needs_restart_labels = False
        try:
            from ..agent_installer import normalize_restart_labels

            needs_restart_labels = bool(
                normalize_restart_labels(".", compose_file=args.file or "", apply=False).get("files")
            )
        except Exception:
            needs_restart_labels = False
        needs_worker, worker_blocked = self._worker_fix_plan(needs_init_containers, init_containers_blocked)
        # celery in a project image without Celery crash-loops for good once
        # worker runs DjangoLux's tasks: removed after the worker step below.
        services_now = set(self.services)
        retire_celery = bool(
            "celery" in services_now
            and ("worker" in services_now or needs_worker == "add")
            and self._celery_unusable()
        )
        if updater_migration_blocked:
            fixes.append(_result(WARN, "dlux-updater-runtime", updater_migration_blocked))
        if init_containers_blocked:
            fixes.append(_result(WARN, "dlux-init-containers", init_containers_blocked))
        if dev_override_blocked:
            fixes.append(_result(WARN, "dev-compose", dev_override_blocked))
        if worker_blocked:
            fixes.append(_result(WARN, "task-worker", worker_blocked))
        # An AHEAD wrapper is deliberately not fixable: the image is the stale
        # side there, and writing the baked copy would downgrade the project.
        stale_wrappers = [
            entry for entry in wrappers.inspect_wrappers(".") if entry["status"] in wrappers.FIXABLE
        ]
        maintenance_legacy = maintenance_migration.inspect(
            Path("."), self._maintenance_compose_files()
        )["legacy"]
        maintenance_unpublished = not maintenance_legacy and any(
            result.get("name") == "maintenance-page" and result.get("level") == WARN for result in results
        )
        obsolete = sorted(OBSOLETE_SERVICES.intersection(self.services))
        proxy_inspection = proxy_cleanup.inspect_legacy_proxy_routes(".", self._maintenance_compose_files())
        if proxy_inspection["unsupported"]:
            fixes.append(
                _result(
                    FAIL,
                    "fix:proxy-routes",
                    "Refusing to rewrite unrecognized pgAdmin proxy routes: "
                    + ", ".join(proxy_inspection["unsupported"]),
                )
            )
            return {"fixes": fixes, "refused": True, "pending": False}
        proxy_routes = proxy_inspection["recognized"]
        media_state = media_migration.inspect(Path("."), self._maintenance_compose_files())
        media_exposed = bool(media_state["rewritable"])
        media_headers = media_state["hardenable"]
        try:
            front_proxy_files = front_proxy.inspect(
                Path("."), self._maintenance_compose_files(), self.build_compose_env()
            )["files"]
        except OSError:
            front_proxy_files = []
        front_proxy_blocked = front_proxy.blocked_reason(Path("."), self.build_compose_env()) if front_proxy_files else ""
        if front_proxy_blocked:
            fixes.append(_result(WARN, "front-proxy", front_proxy_blocked))
            front_proxy_files = []
        try:
            relay_env_files = relay_env.inspect(Path("."), self._maintenance_compose_files())["files"]
        except (OSError, ValueError):
            relay_env_files = []
        from .. import update_policy_env
        from ..stack_cleanup import StackCleanupError

        try:
            update_policy_state = update_policy_env.preview(".", self._maintenance_compose_files())
        except (OSError, ValueError, StackCleanupError):
            update_policy_state = {"files": [], "services": []}
        from .. import admin_pass_env

        try:
            admin_pass_state = admin_pass_env.inspect(".", self._maintenance_compose_files())
        except (OSError, ValueError):
            admin_pass_state = {"files": [], "services": []}
        from .. import celery_env

        try:
            celery_env_state = celery_env.inspect(".", self._maintenance_compose_files())
        except (OSError, ValueError):
            celery_env_state = {"files": [], "services": []}
        try:
            dlux_key_state = dlux_key_env.preview(".", self._maintenance_compose_files())
        except (OSError, ValueError):
            dlux_key_state = {"files": [], "services": []}
        # The version asks Docker, so only when there is a line to add.
        if dlux_key_state["files"] and not self._stack_on_dlux(dlux_key_env.FLOOR):
            dlux_key_state = {"files": [], "services": []}
        try:
            signin_state = signin_env.preview(".", self._maintenance_compose_files(), self._compose_env_with_secrets())
        except (OSError, ValueError):
            signin_state = {"files": [], "services": []}
        if signin_state["files"] and not self._stack_on_dlux(signin_env.FLOOR):
            signin_state = {"files": [], "services": []}
        try:
            https_files = edge.inspect(".", self._maintenance_compose_files(), self._compose_env_with_secrets())["files"]
        except (OSError, ValueError):
            https_files = []
        choices = getattr(self, "_operator_choices", None) or {}
        secret_writes = {
            key: choices[key]
            for key in ("DLUX_FRONT_PROXY", "DLUX_UPDATE_POLICY", guidance.ADMIN_KEY, guidance.DLUX_KEY) if key in choices
        }
        redis_files: List[str] = []
        redis_aof = False
        if redis_persistence.SERVICE in set(self.services) and choices.get("redis") != "keep":
            try:
                redis_plan = redis_persistence.preview(".", self._maintenance_compose_files())
            except (OSError, ValueError, StackCleanupError) as exc:
                redis_plan = {"files": [], "note": f"Cannot plan the redis command rewrite: {exc}"}
            redis_files, redis_aof = redis_plan["files"], bool(redis_plan.get("aof"))
            if not redis_files and redis_plan["note"]:
                fixes.append(_result(WARN, "redis-persistence", redis_plan["note"]))
            elif not redis_files and any(
                result.get("name") == "redis-persistence" and result.get("level") == WARN for result in results
            ):
                fixes.append(_result(
                    WARN, "redis-persistence",
                    "Composer cannot rewrite this redis service's command: it edits a block-style service whose "
                    "command is a list or a plain string, and this one is written another way (a flow mapping "
                    "such as 'redis: {...}', for example). Nothing was changed.",
                    manual=next(
                        str(result.get("manual") or "") for result in results if result.get("name") == "redis-persistence"),
                ))
        redis_corrupt = any(
            result.get("name") == "redis-aof-corrupt" and result.get("level") == FAIL for result in results
        )
        grant_access = getattr(self, "_app_permissions_state", None) or {}
        if not (grant_access.get("wrong") or grant_access.get("missing")):
            grant_access = {}
        from ..stack_cleanup import StackCleanupError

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
        try:
            sending = (
                [] if getattr(self, "_invalid_compose_stamp", None)
                else send_files.preview(".", self._maintenance_compose_files())["files"]
            )
            # Asked last: reading the release can take a throwaway container.
            if sending and not self._stack_on_dlux(send_files.FLOOR):
                sending = []
        except (OSError, ValueError, StackCleanupError) as exc:
            sending = []
            fixes.append(_result(WARN, "send-files", f"Cannot plan the proxy's file route: {exc}"))
        plan: Dict[str, Any] = dict(
            fixes=fixes,
            refused=False,
            legacy=legacy,
            needs_hardening=needs_hardening,
            needs_agent_block_migration=needs_agent_block_migration,
            needs_updater_migration=needs_updater_migration,
            needs_install=needs_install,
            init_host=init_host,
            needs_init_containers=needs_init_containers,
            needs_dev_override_migration=needs_dev_override_migration,
            dev_override_file=dev_override_file,
            base_compose_file=base_compose_file,
            needs_post_start_migration=needs_post_start_migration,
            needs_restart_labels=needs_restart_labels,
            needs_worker=needs_worker,
            retire_celery=retire_celery,
            stale_wrappers=stale_wrappers,
            maintenance_legacy=maintenance_legacy,
            maintenance_unpublished=maintenance_unpublished,
            obsolete=obsolete,
            orphans=list(getattr(self, "_orphan_containers", None) or []),
            agent_temp=self._agent_temp_repair(args),
            proxy_routes=proxy_routes,
            media_exposed=media_exposed,
            media_headers=media_headers,
            send_files=sending,
            front_proxy_files=front_proxy_files,
            relay_env_files=relay_env_files,
            update_policy_files=update_policy_state["files"],
            update_policy_services=update_policy_state.get("services") or [],
            dlux_key_files=dlux_key_state["files"],
            dlux_key_services=dlux_key_state["services"],
            signin_env_files=signin_state["files"],
            signin_env_services=signin_state["services"],
            https_files=https_files,
            admin_pass_files=admin_pass_state["files"],
            admin_pass_services=admin_pass_state["services"],
            celery_env_files=celery_env_state["files"],
            celery_env_services=celery_env_state["services"],
            grant_access=grant_access,
            stamp_repair=stamp_repair,
            redis_files=redis_files,
            redis_aof=redis_aof,
            redis_corrupt=redis_corrupt,
            secret_writes=secret_writes,
            owner_heal=(
                stack_owner.root_owned(".", extra=self._maintenance_compose_files())
                if stack_owner.can_heal() else []
            ),
        )
        mixed = getattr(self, "_mixed_endings", None) or []
        if stack_files.in_repository("."):
            held = self._hold_file_repairs(plan)
            if held:
                fixes.append(_result(
                    WARN, "stack-files",
                    f"Not changed here, because the repository owns the stack files ({stack_files.FILENAME}): "
                    + stack_files.describe(held, repository=True) + ".",
                    fix=stack_files.IN_THE_REPOSITORY,
                    manual="make these changes in the repository, then deploy: "
                    + stack_files.describe(held, repository=True),
                ))
            # The deploy brings the secrets too: an answer written here would be lost with the next one.
            plan["secret_writes"] = {}
        elif mixed:
            held = self._hold_file_repairs(plan)
            if held:
                fixes.append(_result(
                    WARN, "line-endings",
                    f"No stack file was changed: {', '.join(mixed)} mix{'es' if len(mixed) == 1 else ''} line "
                    "endings (see line-endings).",
                    manual=f"convert {' '.join(mixed)} to one line-ending style by hand, then ./start.sh check --fix",
                ))
        plan["pending"] = bool(
            any(plan.get(key) for key in (*self._FILE_REPAIRS, *self._SERVER_REPAIRS)) or plan["stamp_repair"]["files"]
        )
        return plan

    def _hold_file_repairs(self, plan: Dict[str, Any]) -> List[str]:
        """Take every repair that writes a stack file out of the plan; the keys of those that were in it."""
        held = [key for key in self._FILE_REPAIRS if plan.get(key)]
        for key in held:
            plan[key] = type(plan[key])()
        if plan["stamp_repair"]["files"]:
            held.append("stamp_repair")
            plan["stamp_repair"] = dict(plan["stamp_repair"], files=[])
        return held

    #: Plan keys whose repair writes a stack file (everything but the grant, the
    #: page publish, the redis recovery and the secrets answers).
    _FILE_REPAIRS = (
        "legacy", "needs_hardening", "needs_agent_block_migration", "needs_updater_migration", "needs_install",
        "needs_init_containers", "needs_dev_override_migration", "needs_post_start_migration", "needs_restart_labels",
        "needs_worker", "retire_celery", "stale_wrappers", "maintenance_legacy", "obsolete", "proxy_routes",
        "media_exposed", "media_headers", "send_files", "front_proxy_files", "relay_env_files", "update_policy_files", "admin_pass_files",
        "dlux_key_files", "signin_env_files", "https_files",
        "celery_env_files",
        "redis_files",
    )
    #: Repairs of the server itself: they write no stack file.
    _SERVER_REPAIRS = (
        "maintenance_unpublished", "grant_access", "redis_corrupt", "secret_writes", "owner_heal", "orphans", "agent_temp",
    )
