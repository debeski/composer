"""Repairs that carry a value from the secrets file to the services that read it, and Redis's persistence.

Each repair has its words for the confirmation (``_explain_``) and its work (``_apply_``) side by side:
the first is a promise about the second.
"""

from typing import Any, Dict, List

from .. import (
    admin_pass_env, celery_env, dlux_key_env, redis_persistence, relay_env, signin_env, stack_lifecycle,
    update_policy_env,
)
from ..stack_cleanup import StackCleanupError
from .findings import _result, FAIL, OK


class SettingRepairsMixin:
    def _explain_update_policy(self, plan: Dict[str, Any], consequences: List[str]) -> None:
        update_policy_files = plan["update_policy_files"]
        update_policy_services = plan.get("update_policy_services") or self._policy_reader_list()
        if update_policy_files:
            consequences.append(
                f"Pass DLUX_UPDATE_POLICY from the secrets file to {stack_lifecycle.join(update_policy_services)} in "
                f"their own environment ({', '.join(update_policy_files)}), so the resident pair enforces the "
                "deployment update policy; services that share x-environment with them, such as db, are not "
                "changed. The original is archived under .xclude/composer-check/; run './start.sh' afterwards to "
                f"recreate {stack_lifecycle.join(update_policy_services)}."
            )

    def _apply_update_policy(self, plan: Dict[str, Any], fixes: List[Dict[str, Any]]) -> None:
        """DLUX_UPDATE_POLICY reaches the services that enforce it."""
        update_policy_files = plan["update_policy_files"]
        if update_policy_files:
            try:
                outcome = update_policy_env.migrate(
                    ".", self._maintenance_compose_files(), environment=self._compose_env_with_secrets())
                if outcome["applied"]:
                    fixes.append(_result(
                        OK, "fix:update-policy",
                        f"{stack_lifecycle.join(outcome['services'])} read DLUX_UPDATE_POLICY: "
                        + ", ".join(outcome["files"])
                        + ". Backup: " + outcome["backup_root"],
                    ))
            except (OSError, ValueError, StackCleanupError) as exc:
                fixes.append(_result(FAIL, "fix:update-policy", str(exc)))

    def _explain_dlux_key(self, plan: Dict[str, Any], consequences: List[str]) -> None:
        if plan.get("dlux_key_files"):
            readers = stack_lifecycle.join(plan["dlux_key_services"])
            consequences.append(
                f"Pass DLUX_KEY from the secrets file to {readers} ({', '.join(plan['dlux_key_files'])}), beside "
                "DJANGO_SECRET_KEY, so they can open what DjangoLux locks with it. No other service changes. The "
                "original is archived under .xclude/composer-check/."
            )

    def _apply_dlux_key(self, plan: Dict[str, Any], fixes: List[Dict[str, Any]]) -> None:
        """DLUX_KEY reaches the services that open stored secrets."""
        if plan.get("dlux_key_files"):
            try:
                outcome = dlux_key_env.migrate(
                    ".", self._maintenance_compose_files(), environment=self._compose_env_with_secrets())
                if outcome["applied"]:
                    fixes.append(_result(
                        OK, "fix:dlux-key",
                        f"{stack_lifecycle.join(outcome['services'])} receive DLUX_KEY: "
                        + ", ".join(outcome["files"]) + ". Backup: " + outcome["backup_root"],
                    ))
            except (OSError, ValueError, StackCleanupError) as exc:
                fixes.append(_result(FAIL, "fix:dlux-key", str(exc)))

    def _explain_signin_env(self, plan: Dict[str, Any], consequences: List[str]) -> None:
        if plan.get("signin_env_files"):
            consequences.append(
                f"Pass the Google and Apple sign-in values to {stack_lifecycle.join(plan['signin_env_services'])} "
                f"({', '.join(plan['signin_env_files'])}), and mount Apple's key file there when it is in "
                f"{signin_env.HOST_FOLDER}/, readable by the app's user. No other service changes. The original is archived under "
                ".xclude/composer-check/."
            )

    def _apply_signin_env(self, plan: Dict[str, Any], fixes: List[Dict[str, Any]]) -> None:
        """The Google and Apple sign-in values reach web and worker."""
        if plan.get("signin_env_files"):
            try:
                outcome = signin_env.migrate(
                    ".", self._maintenance_compose_files(), self._compose_env_with_secrets())
                if outcome["applied"]:
                    fixes.append(_result(
                        OK, "fix:signin-env",
                        f"{stack_lifecycle.join(outcome['services'])} receive the sign-in values: "
                        + ", ".join(outcome["files"]) + ". Backup: " + outcome["backup_root"],
                    ))
            except (OSError, ValueError, StackCleanupError) as exc:
                fixes.append(_result(FAIL, "fix:signin-env", str(exc)))

    def _explain_admin_pass(self, plan: Dict[str, Any], consequences: List[str]) -> None:
        admin_pass_files = plan.get("admin_pass_files") or []
        if admin_pass_files:
            consequences.append(
                "Drop the default 'admin' from ADMIN_PASS (" + ", ".join(admin_pass_files) + "), as DjangoLux's "
                "scaffold passes it: without ADMIN_PASS in the secrets file the services then receive an empty "
                "value instead of the published password. The secrets file is not read or changed; the original "
                "is archived under .xclude/composer-check/."
            )

    def _apply_admin_pass(self, plan: Dict[str, Any], fixes: List[Dict[str, Any]]) -> None:
        """ADMIN_PASS loses its published default."""
        admin_pass_files = plan.get("admin_pass_files") or []
        if admin_pass_files:
            try:
                outcome = admin_pass_env.migrate(
                    ".", self._maintenance_compose_files(), environment=self._compose_env_with_secrets())
                if outcome["applied"]:
                    fixes.append(_result(
                        OK, "fix:admin-pass-default",
                        "ADMIN_PASS is passed with no default, as DjangoLux's scaffold passes it: "
                        + ", ".join(outcome["files"]) + ". Backup: " + outcome["backup_root"],
                    ))
            except (OSError, ValueError, StackCleanupError) as exc:
                fixes.append(_result(FAIL, "fix:admin-pass-default", str(exc)))

    def _explain_celery_env(self, plan: Dict[str, Any], consequences: List[str]) -> None:
        celery_env_files = plan.get("celery_env_files") or []
        if celery_env_files:
            consequences.append(
                "Remove the old scaffold's CELERY_BROKER_URL / CELERY_RESULT_BACKEND lines ("
                + ", ".join(celery_env_files) + "): no service runs Celery, and a settings file that still reads "
                "them falls back to the same values. The original is archived under .xclude/composer-check/, and "
                "the services whose environment changes are recreated."
            )

    def _apply_celery_env(self, plan: Dict[str, Any], fixes: List[Dict[str, Any]]) -> None:
        """The old scaffold's CELERY_* lines go once nothing reads them."""
        celery_env_files = plan.get("celery_env_files") or []
        if celery_env_files:
            try:
                outcome = celery_env.migrate(
                    ".", self._maintenance_compose_files(), environment=self._compose_env_with_secrets())
                if outcome["applied"]:
                    fixes.append(_result(
                        OK, "fix:celery-env",
                        "Removed the old scaffold's CELERY_* lines no service reads: "
                        + ", ".join(outcome["files"]) + ". Backup: " + outcome["backup_root"],
                    ))
            except (OSError, ValueError, StackCleanupError) as exc:
                fixes.append(_result(
                    FAIL, "fix:celery-env", str(exc),
                    manual="remove the CELERY_BROKER_URL and CELERY_RESULT_BACKEND lines from the Compose files by "
                    "hand, then ./start.sh",
                ))

    def _explain_relay_env(self, plan: Dict[str, Any], consequences: List[str]) -> None:
        relay_env_files = plan["relay_env_files"]
        if relay_env_files:
            consequences.append(
                "Share the SMTP relay's host, port, encryption and user with web and worker so DjangoLux's "
                "Email step can show them, and pass the relay its certificate settings (SMTP_RELAY_TLS_VERIFY, "
                "SMTP_RELAY_CA_FILE) (" + ", ".join(relay_env_files) + "). The password stays on "
                "smtp-relay; web only learns whether one is set. The Compose configuration is validated, the "
                "original archived under .xclude/composer-check/ and running web, worker and smtp-relay "
                "recreated."
            )

    def _apply_relay_env(self, plan: Dict[str, Any], fixes: List[Dict[str, Any]]) -> None:
        """web and worker see the mail relay's settings."""
        relay_env_files = plan["relay_env_files"]
        if relay_env_files:
            try:
                outcome = relay_env.migrate(
                    ".", self._maintenance_compose_files(), environment=self._compose_env_with_secrets()
                )
                if outcome["applied"]:
                    sharing = stack_lifecycle.join(
                        name for name in ("web", "worker", "smtp-relay") if name in set(self.services)
                    ) or "The services"
                    detail = (
                        f"{sharing} share the SMTP relay's settings (password excepted): "
                        + ", ".join(outcome["files"])
                    )
                    if outcome["recreated"]:
                        detail += f"; recreated {', '.join(outcome['recreated'])}"
                        self._note_recreated(outcome["recreated"])
                    fixes.append(_result(OK, "fix:relay-env", f"{detail}. Backup: {outcome['backup_root']}"))
            except (OSError, ValueError, StackCleanupError) as exc:
                fixes.append(_result(FAIL, "fix:relay-env", str(exc)))

    def _explain_redis(self, plan: Dict[str, Any], consequences: List[str]) -> None:
        redis_files = plan["redis_files"]
        redis_corrupt = plan["redis_corrupt"]
        if redis_corrupt:
            consequences.append(
                "Recover Redis from its damaged append-only file: stop redis, move the append-only files on its "
                "volume aside into aof-archive/<UTC time>/ on the same volume (kept, not deleted) with a one-off "
                "container that has no network, switch it to snapshots and recreate it. Users sign in once more."
            )
        if redis_files and not plan.get("redis_aof", True):
            consequences.append(
                f"Add --stop-writes-on-bgsave-error no to redis's command ({', '.join(redis_files)}): with a full disk Redis "
                "goes on from memory instead of refusing every write. The original is archived under "
                ".xclude/composer-check/ and redis is recreated."
            )
        elif redis_files:
            consequences.append(
                "Switch Redis from an append-only file to RDB snapshots (" + ", ".join(redis_files) + "): "
                "--appendonly no --save 60 1, its other flags kept. A hard stop can leave a half-written "
                "append-only file Redis refuses to start from; a snapshot is renamed into place only when "
                "complete. Up to about a minute of cache and sessions can be lost after a crash. The original is "
                "archived under .xclude/composer-check/ and redis is recreated."
            )

    def _apply_redis(self, plan: Dict[str, Any], fixes: List[Dict[str, Any]]) -> None:
        """Redis is recovered from a damaged file, then switched to snapshots."""
        redis_files = plan["redis_files"]
        redis_corrupt = plan["redis_corrupt"]
        if redis_corrupt:
            fixes.append(self._recover_redis_aof())
        if redis_files:
            try:
                outcome = redis_persistence.migrate(
                    ".", self._maintenance_compose_files(), environment=self._compose_env_with_secrets()
                )
                if outcome["applied"]:
                    fixes.append(_result(
                        OK, "fix:redis-persistence",
                        ("Redis keeps RDB snapshots (--appendonly no --save 60 1, its other flags kept): "
                         if plan.get("redis_aof", True) else
                         "Redis keeps taking writes when a snapshot fails (--stop-writes-on-bgsave-error no): ")
                        + ", ".join(outcome["files"]) + f". Backup: {outcome['backup_root']}",
                    ))
            except (OSError, StackCleanupError) as exc:
                fixes.append(_result(FAIL, "fix:redis-persistence", str(exc)))
