"""What `check --fix` would do on this stack, read-only: one key per repair, and which repairs are held where the stack files must not be written."""

from typing import Any, Dict, List

from .. import guidance, proxy_cleanup, stack_files, stack_owner, wrappers
from ..stack_cleanup import OBSOLETE_SERVICES
from .findings import _result, FAIL, WARN


class FixPlanMixin:
    def _fix_plan(self, args, results: List[Dict[str, Any]]) -> Dict[str, Any]:
        """What ``check --fix`` would do on this stack: each repair's flag, read-only.

        ``_maybe_fix`` lists, confirms and applies it; the Operations preview
        reads from it the services an apply would remove and recreate.
        """
        fixes: List[Dict[str, Any]] = []
        plan: Dict[str, Any] = {"fixes": fixes, "refused": False, **self._plan_resident_block(args)}
        plan["needs_updater_migration"], updater_migration_blocked = self._plan_updater_runtime(args)
        plan["needs_install"] = self._plan_install(args)
        plan["init_host"], needs_init_containers, init_containers_blocked = self._plan_init_containers(args)
        plan["needs_init_containers"] = needs_init_containers
        dev_override, dev_override_blocked = self._plan_dev_override(args, init_containers_blocked)
        plan.update(dev_override, **self._plan_labels(args))
        needs_worker, worker_blocked = self._worker_fix_plan(needs_init_containers, init_containers_blocked)
        plan["retire_celery"] = self._plan_celery(needs_worker)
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
        plan["stale_wrappers"] = [
            entry for entry in wrappers.inspect_wrappers(".") if entry["status"] in wrappers.FIXABLE
        ]
        plan.update(self._plan_maintenance_page(results))
        plan["obsolete"] = sorted(OBSOLETE_SERVICES.intersection(self.services))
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
        plan["proxy_routes"] = proxy_inspection["recognized"]
        plan.update(self._plan_stored_files())
        plan["front_proxy_files"] = self._plan_front_proxy(fixes)
        plan.update(self._plan_settings())
        plan["https_files"] = self._plan_https()
        choices = getattr(self, "_operator_choices", None) or {}
        plan["secret_writes"] = {
            key: choices[key]
            for key in ("DLUX_FRONT_PROXY", "DLUX_UPDATE_POLICY", guidance.ADMIN_KEY, guidance.DLUX_KEY) if key in choices
        }
        plan.update(self._plan_redis(results, choices, fixes))
        grant_access = getattr(self, "_app_permissions_state", None) or {}
        if not (grant_access.get("wrong") or grant_access.get("missing")):
            grant_access = {}
        plan["grant_access"] = grant_access
        plan["stamp_repair"], plan["needs_worker"] = self._plan_stamps(needs_worker, fixes)
        plan["send_files"] = self._plan_send_files(fixes)
        plan["orphans"] = list(getattr(self, "_orphan_containers", None) or [])
        plan["agent_temp"] = self._agent_temp_repair(args)
        plan["owner_heal"] = (
            stack_owner.root_owned(".", extra=self._maintenance_compose_files())
            if stack_owner.can_heal() else []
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
