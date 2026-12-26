"""Confirms the plan of a `check --fix` run and applies its repairs, in their fixed order."""

import errno
from pathlib import Path
from typing import Any, Dict, List

from .. import confirmation, stack_lifecycle
from ..proxy_cleanup import PROXY_ROUTE_FILES
from ..stack_schema import read_only_files, read_only_message
from .findings import _result, _stopped, FAIL, WARN


class ApplyFixesMixin:
    def _read_only_stack_files(self, extra=()) -> List[Path]:
        """The Compose files (and ``extra``) this process cannot write; a repair that writes them is held."""
        files = [Path(name) for name in dict.fromkeys([*self._maintenance_compose_files(), *extra]) if Path(name).is_file()]
        return read_only_files(files)

    @staticmethod
    def _read_only_stack_files_only(names) -> List[Path]:
        return read_only_files([Path(name) for name in names if Path(name).is_file()])

    def _maybe_fix(self, args, results: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
        plan = self._fix_plan(args, results)
        fixes = plan["fixes"]
        if plan["refused"] or not plan["pending"]:
            return fixes
        try:
            return self._apply_fixes(args, results, plan)
        except OSError as exc:
            # Nothing is recreated on files a stopped run left halfway through its list.
            self._fix_confirmed, self._fix_stopped = False, True
            return [*fixes, _stopped(exc)]

    def _apply_fixes(self, args, results: List[Dict[str, Any]], plan: Dict[str, Any]) -> List[Dict[str, Any]]:
        """Confirm the plan, then run its repairs in the one order that works: each reads what the ones before it left.

        Every repair appends to ``plan["fixes"]`` itself, so ``_maybe_fix`` can still report what was done when a
        later one is stopped by the filesystem. What each needs of the others is said where it is defined.
        """
        fixes = plan["fixes"]
        if not confirmation.confirm(
            "composer check --fix will apply safe stack migrations",
            self._fix_consequences(plan, args),
            assume_yes=getattr(args, "yes", False),
        ):
            fixes.append(_result(WARN, "fix", "Changes declined."))
            return fixes
        self._fix_confirmed = True
        if getattr(self, "_capture_lifecycle", False):
            # After the answer, before the first write: what the stack runs now.
            self._fix_baseline = self._lifecycle_baseline()
        self._apply_owner_heal(plan, fixes)
        if getattr(self, "_capture_lifecycle", False):
            # Its place on the disk, before a repair writes: a run a full disk stops can still name what it left.
            try:
                stack_lifecycle.reserve_pending(Path("."))
            except OSError as exc:
                if exc.errno in (errno.ENOSPC, errno.EDQUOT):
                    raise
                # A folder Composer cannot write: the repairs that touch no file still run, the others say so themselves.
        self._apply_secret_writes(plan, fixes)
        self._apply_orphans(plan, fixes)
        self._apply_agent_temp(plan, fixes)
        plan = self._hold_read_only(plan, fixes)
        self._apply_wrappers(plan, fixes)
        self._apply_maintenance_page(plan, fixes)
        self._apply_stored_files(plan, fixes)
        self._apply_front_proxy(plan, fixes)
        self._apply_update_policy(plan, fixes)
        self._apply_dlux_key(plan, fixes)
        self._apply_signin_env(plan, fixes)
        self._apply_admin_pass(plan, fixes)
        self._apply_celery_env(plan, fixes)
        self._apply_relay_env(plan, fixes)
        self._apply_redis(plan, fixes)
        if not self._apply_retired_services(plan, fixes):
            return fixes
        self._apply_init_containers(args, plan, fixes)
        self._apply_dev_override(plan, fixes)
        self._apply_install(args, plan, fixes)
        self._apply_legacy_topology(args, plan, fixes)
        self._apply_hardening(args, plan, fixes)
        self._apply_resident_block(args, plan, fixes)
        self._apply_updater_runtime(args, plan, fixes)
        self._apply_post_start_label(args, plan, fixes)
        self._apply_restart_labels(args, plan, fixes)
        self._apply_data_access(plan, fixes)
        # Last: they build on what the steps above made of an older layout.
        worker_entry = self._apply_worker(plan, fixes)
        self._apply_celery(plan, fixes, worker_entry)
        self._apply_https(plan, fixes)
        self._apply_send_files(plan, fixes)
        self._apply_stamps(plan, fixes)
        return fixes

    def _fix_consequences(self, plan: Dict[str, Any], args) -> List[str]:
        """What the operator confirms: each repair's own words, in the order they read best, then what restarts."""
        consequences: List[str] = []
        self._explain_owner_heal(plan, consequences)
        self._explain_secret_writes(plan, consequences)
        self._explain_maintenance_page(plan, consequences)
        self._explain_stored_files(plan, consequences)
        self._explain_front_proxy(plan, consequences)
        self._explain_relay_env(plan, consequences)
        self._explain_redis(plan, consequences)
        self._explain_update_policy(plan, consequences)
        self._explain_dlux_key(plan, consequences)
        self._explain_signin_env(plan, consequences)
        self._explain_https(plan, consequences)
        self._explain_admin_pass(plan, consequences)
        self._explain_celery_env(plan, consequences)
        self._explain_data_access(plan, consequences)
        self._explain_wrappers(plan, consequences)
        self._explain_retired_services(plan, consequences)
        self._explain_orphans(plan, consequences)
        self._explain_agent_temp(plan, consequences)
        self._explain_proxy_routes(plan, consequences)
        self._explain_legacy_topology(plan, consequences)
        self._explain_init_containers(plan, consequences)
        self._explain_dev_override(plan, consequences)
        self._explain_worker(plan, consequences)
        self._explain_celery(plan, consequences)
        self._explain_send_files(plan, consequences)
        self._explain_stamps(plan, consequences)
        self._explain_install(plan, consequences)
        self._explain_hardening(plan, consequences)
        self._explain_resident_block(plan, consequences)
        self._explain_updater_runtime(plan, consequences)
        self._explain_post_start_label(plan, consequences)
        self._explain_restart_labels(plan, consequences)
        consequences.extend(
            [
                "Validate the candidate with docker compose config before replacement.",
                "Preserve original deployment files under .xclude/.",
            ]
        )
        consequences.extend(self._lifecycle_consequences(plan, args))
        return consequences

    #: Repairs that rewrite a Compose file in place, and the names the report gives them, in its order.
    _COMPOSE_REPAIRS = (
        ("obsolete-stack", "obsolete"), ("dlux-init-containers", "needs_init_containers"),
        ("dev-compose", "needs_dev_override_migration"), ("install-composer", "needs_install"),
        ("agent-enable", "legacy"), ("executor-enable", "needs_hardening"),
        ("resident-block", "needs_agent_block_migration"), ("dlux-updater-runtime", "needs_updater_migration"),
        ("post-start-label", "needs_post_start_migration"), ("restart-labels", "needs_restart_labels"),
        ("maintenance-page", "maintenance_legacy"),
    )
    #: The same for the proxy files.
    _PROXY_REPAIRS = (("proxy-routes", "proxy_routes"), ("maintenance-page", "maintenance_legacy"))

    def _hold_read_only(self, plan: Dict[str, Any], fixes: List[Dict[str, Any]]) -> Dict[str, Any]:
        """The plan without the repairs a read-only file would stop part way through their in-place write.

        They are held together, before any of them validates or archives. A copy: ``fixes`` stays the plan's own list.
        The other repairs refuse a read-only file themselves.
        """
        compose_repairs = [name for name, key in self._COMPOSE_REPAIRS if plan[key]]
        proxy_repairs = [name for name, key in self._PROXY_REPAIRS if plan[key]]
        read_only = self._read_only_stack_files() if compose_repairs else []
        proxy_read_only = self._read_only_stack_files_only(
            [str(path) for path in PROXY_ROUTE_FILES]
        ) if proxy_repairs else []
        if not read_only and not proxy_read_only:
            return plan
        held = list(dict.fromkeys((compose_repairs if read_only else []) + (proxy_repairs if proxy_read_only else [])))
        fixes.append(_result(
            FAIL, "fix:read-only-files",
            read_only_message(".", [*read_only, *proxy_read_only]) + f" Held: {', '.join(held)}.",
        ))
        dropped = (self._COMPOSE_REPAIRS if read_only else ()) + (self._PROXY_REPAIRS if proxy_read_only else ())
        return {**plan, **{key: type(plan[key])() for _, key in dropped}}
