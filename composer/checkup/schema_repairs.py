"""The repairs of stack schema 5: the worker service, celery's removal, and stamps that disagree.

Each repair has its words for the confirmation (``_explain_``) and its work (``_apply_``) side by side:
the first is a promise about the second.
"""

from typing import Any, Dict, List, Optional

from .. import stack_layout, worker_migration
from ..stack_cleanup import StackCleanupError
from .findings import _result, FAIL, OK, WARN


class SchemaRepairsMixin:
    def _explain_worker(self, plan: Dict[str, Any], consequences: List[str]) -> None:
        needs_worker = plan["needs_worker"]
        if needs_worker == "add":
            consequences.append(
                "Add DjangoLux's task worker (stack schema 5): copy celery, with its mounts and "
                "environment, to a new 'worker' service that runs 'manage.py dlux_worker', and "
                "move the init containers (dlux_reconcile, migrator) and DLUX_BOOT_GATE=apply "
                "to it. celery stays for the project's own tasks. Add worker to "
                "COMPOSER_AGENT_RESTART_SERVICES, mirror a compose.dev.yml celery override in "
                "development, and restamp schema 4 files to 5. The next deploy starts worker."
            )
        elif needs_worker:
            consequences.append(
                "Finish stack schema 5: mirror the compose.dev.yml celery override for worker "
                "in development, and bring the stack's schema stamps to 5."
            )

    def _apply_worker(self, plan: Dict[str, Any], fixes: List[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
        """worker is added, or the stack is brought to schema 5. Returns its own entry, which the celery step may correct."""
        needs_worker = plan["needs_worker"]
        # Last: it builds on what the steps above made of an older layout.
        worker_entry = None
        if needs_worker:
            try:
                outcome = worker_migration.migrate(
                    ".", self._maintenance_compose_files(), environment=self.build_compose_env()
                )
                if needs_worker == "add":
                    detail = f"Added the worker service (stack schema 5): {', '.join(outcome['files'])}."
                    if getattr(self, "dev_mode", False):
                        detail += " Build and start it with './start.sh -d -b'."
                else:
                    detail = f"Brought the stack to schema 5: {', '.join(outcome['files'])}."
                if outcome["notes"]:
                    detail += " " + " ".join(outcome["notes"])
                worker_entry = _result(OK, "fix:task-worker", f"{detail} Backup: {outcome['backup_root'] or 'n/a'}")
                fixes.append(worker_entry)
            except (OSError, StackCleanupError) as exc:
                fixes.append(_result(FAIL, "fix:task-worker", str(exc)))
        return worker_entry

    def _explain_celery(self, plan: Dict[str, Any], consequences: List[str]) -> None:
        retire_celery = plan["retire_celery"]
        if retire_celery:
            consequences.append(
                f"Remove celery: {self._celery_unusable()} worker runs DjangoLux's tasks. Its service block "
                "(and a compose.dev.yml override) leaves the Compose files and COMPOSER_AGENT_RESTART_SERVICES, "
                "its container is stopped and removed, and volumes are kept. The configuration is validated "
                "first and the originals archived under .xclude/composer-check/; restoring them brings celery back."
            )

    def _apply_celery(self, plan: Dict[str, Any], fixes: List[Dict[str, Any]], worker_entry: Optional[Dict[str, Any]]) -> None:
        """celery is removed where its image cannot run it, unless the worker step failed."""
        retire_celery = plan["retire_celery"]
        if retire_celery and not any(
            entry["name"] == "fix:task-worker" and entry["level"] == FAIL for entry in fixes
        ):
            try:
                outcome = worker_migration.retire_celery(
                    ".", self._maintenance_compose_files(), environment=self.build_compose_env()
                )
                if outcome["applied"]:
                    fixes.append(_result(
                        OK, "fix:celery",
                        f"Removed celery ({', '.join(outcome['files'])}); its container is gone and worker runs "
                        f"DjangoLux's tasks. Backup: {outcome['backup_root']}",
                    ))
                    if worker_entry is not None and worker_migration.DEV_OVERRIDE in outcome["files"]:
                        # Removing celery mirrored the development override onto worker.
                        worker_entry["message"] = worker_entry["message"].replace(
                            f" {worker_migration.DEV_WAITS_NOTE}", ""
                        )
                    fixes.extend(self._finish_schema_after_celery())
            except (OSError, StackCleanupError) as exc:
                fixes.append(_result(FAIL, "fix:celery", str(exc)))

    def _explain_stamps(self, plan: Dict[str, Any], consequences: List[str]) -> None:
        stamp_repair = plan["stamp_repair"]
        if stamp_repair["files"]:
            consequences.append(
                f"Restamp {', '.join(stamp_repair['files'])} to stack schema {stamp_repair['schema']}, the schema "
                "the stack's files follow: their own stamps disagree (a restamp changed only some of them), and "
                "DjangoLux reads DLUX_STACK_SCHEMA. Only the stamps change; the secrets file is replaced by a new copy "
                "renamed over it (0600, same owner) and not copied to the archive."
            )

    def _apply_stamps(self, plan: Dict[str, Any], fixes: List[Dict[str, Any]]) -> None:
        """Stamps that disagree are brought together. After every step that restamps: it reads the files they left."""
        stamp_repair = plan["stamp_repair"]
        # After every step that restamps: it re-reads the files they left.
        if stamp_repair["files"]:
            try:
                outcome = stack_layout.repair(
                    ".", self._maintenance_compose_files(), environment=self.build_compose_env()
                )
                if outcome["applied"]:
                    detail = f"Restamped {', '.join(outcome['files'])} to stack schema {outcome['schema']}."
                    if outcome["notes"]:
                        detail += " " + " ".join(outcome["notes"])
                    fixes.append(_result(OK, "fix:stack-schema", f"{detail} Backup: {outcome['backup_root']}"))
                elif outcome["notes"]:
                    fixes.append(_result(WARN, "fix:stack-schema", " ".join(outcome["notes"])))
            except (OSError, StackCleanupError) as exc:
                fixes.append(_result(FAIL, "fix:stack-schema", str(exc)))

    def _finish_schema_after_celery(self) -> List[Dict[str, Any]]:
        """Restamp what the celery removal made ready for schema 5 (``compose.dev.yml``), in the same run.

        The schema step stamps a development override only once it overrides
        worker; removing celery moves that override to worker after the step ran,
        so without this the next ``check --fix`` did the restamp.
        """

        if not worker_migration.pending(".", self._maintenance_compose_files())["stamp"]:
            return []
        try:
            outcome = worker_migration.migrate(".", self._maintenance_compose_files(), environment=self.build_compose_env())
        except (OSError, StackCleanupError) as exc:
            return [_result(FAIL, "fix:stack-schema", str(exc))]
        if not outcome.get("files"):
            return []
        return [_result(
            OK, "fix:stack-schema",
            f"Brought the stack to schema 5: {', '.join(outcome['files'])}. Backup: {outcome['backup_root'] or 'n/a'}",
        )]
