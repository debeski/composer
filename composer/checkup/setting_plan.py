"""What `check --fix` would change in the lines that carry a value to a service, and in Redis's command. Reads only."""

from pathlib import Path
from typing import Any, Dict, List

from .. import admin_pass_env, celery_env, dlux_key_env, redis_persistence, relay_env, signin_env, update_policy_env
from ..stack_cleanup import StackCleanupError
from .findings import _result, FAIL, WARN


class SettingPlanMixin:
    def _plan_settings(self) -> Dict[str, List[str]]:
        """Files to change and services concerned, per setting. A stack too old for a value is not asked to pass it."""
        try:
            relay_env_files = relay_env.inspect(Path("."), self._maintenance_compose_files())["files"]
        except (OSError, ValueError):
            relay_env_files = []

        try:
            update_policy_state = update_policy_env.preview(".", self._maintenance_compose_files())
        except (OSError, ValueError, StackCleanupError):
            update_policy_state = {"files": [], "services": []}
        try:
            admin_pass_state = admin_pass_env.inspect(".", self._maintenance_compose_files())
        except (OSError, ValueError):
            admin_pass_state = {"files": [], "services": []}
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
        return {
            "relay_env_files": relay_env_files,
            "update_policy_files": update_policy_state["files"],
            "update_policy_services": update_policy_state.get("services") or [],
            "dlux_key_files": dlux_key_state["files"], "dlux_key_services": dlux_key_state["services"],
            "signin_env_files": signin_state["files"], "signin_env_services": signin_state["services"],
            "admin_pass_files": admin_pass_state["files"], "admin_pass_services": admin_pass_state["services"],
            "celery_env_files": celery_env_state["files"], "celery_env_services": celery_env_state["services"],
        }

    def _plan_redis(self, results: List[Dict[str, Any]], choices: Dict[str, Any], fixes: List[Dict[str, Any]]) -> Dict[str, Any]:
        """The command rewrite, unless the operator keeps the append-only file, and the recovery of a damaged one."""
        redis_files: List[str] = []
        redis_aof = False
        if redis_persistence.SERVICE in set(self.services) and choices.get("redis") != "keep":
            try:
                redis_plan = redis_persistence.preview(".", self._maintenance_compose_files())
            except (OSError, ValueError, StackCleanupError) as exc:
                redis_plan = {"files": [], "note": f"Cannot plan the redis command rewrite: {exc}"}
            redis_files, redis_aof = redis_plan["files"], bool(redis_plan.get("aof"))
            wanted = any(
                result.get("name") == "redis-persistence" and result.get("level") == WARN for result in results
            )
            if wanted and not redis_files and redis_plan["note"]:
                fixes.append(_result(WARN, "redis-persistence", redis_plan["note"]))
            elif wanted and not redis_files:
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
        return {"redis_files": redis_files, "redis_aof": redis_aof, "redis_corrupt": redis_corrupt}
