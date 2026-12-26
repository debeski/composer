"""The schema 5 step itself: what is left to do, its preview, and the validated write. It recreates nothing; the next deploy starts worker."""

from __future__ import annotations

import shutil
import subprocess
from pathlib import Path
from typing import Any, Dict, List, Mapping, Sequence

from .. import compose_edit
from ..safe_files import read_stack_text
from ..stack_cleanup import _archive_root, StackCleanupError
from ..stack_schema import ensure_writable, preview_diff, secrets_note, write_updates
from .project_files import _sources
from .schema_stamps import _stamps, TARGET_SCHEMA
from .service_entries import _services, CELERY, WORKER, WorkerMigrationError
from .worker_service import migrate_compose, migrate_dev_override


def pending(project_dir: str, compose_files: Sequence[str]) -> Dict[str, bool]:
    """What is left to do, as ``{"compose", "dev", "stamp"}``. Writes nothing.

    ``compose``: the base file has celery and no worker. ``dev``: the active
    development override has a celery override and no worker one. ``stamp``: the
    base file has worker but its stamps can still be brought to 5.
    """
    project_root = Path(project_dir).resolve()
    nothing = {"compose": False, "dev": False, "stamp": False}
    try:
        base, dev = _sources(project_root, compose_files)
    except StackCleanupError:
        return nothing
    base_services = _services(read_stack_text(base))
    dev_services = _services(read_stack_text(dev)) if dev else set()
    result = {
        "compose": CELERY in base_services and WORKER not in base_services,
        "dev": CELERY in dev_services and WORKER not in dev_services,
        "stamp": False,
    }
    if WORKER in base_services and not result["dev"]:
        try:
            result["stamp"] = bool(_plan(project_root, compose_files)[1])
        except StackCleanupError:
            pass
    return result


def _plan(project_root: Path, compose_files: Sequence[str]):
    """``(sources, updates, notes)``: every rewrite ``migrate`` makes, and caveats."""
    project_root = Path(project_root).resolve()
    base, dev = _sources(project_root, compose_files)
    sources = [base] + ([dev] if dev else [])
    updates: Dict[Path, str] = {}
    notes: List[str] = []
    base_text = read_stack_text(base)
    migrated = migrate_compose(base_text)
    if migrated != base_text:
        updates[base] = migrated
    if WORKER not in _services(migrated):
        return sources, updates, notes
    if dev is not None:
        dev_text = read_stack_text(dev)
        mirrored = migrate_dev_override(dev_text)
        if mirrored != dev_text:
            updates[dev] = mirrored
    _stamps(project_root, compose_files, sources, base, updates, notes)
    return sources, updates, notes


def preview(project_dir: str, compose_files: Sequence[str]) -> Dict[str, Any]:
    """What ``migrate`` would change, as unified diffs. Writes nothing."""
    project_root = Path(project_dir).resolve()
    _sources_, updates, notes = _plan(project_root, compose_files)
    if not updates:
        return {"files": [], "diff": "", "note": ""}
    secrets = secrets_note(project_root, updates, TARGET_SCHEMA)
    return {
        "files": sorted(str(path.relative_to(project_root)) for path in updates),
        "diff": preview_diff(project_root, updates),
        "note": " ".join(
            ["The Compose configuration is validated first; the next deploy starts worker."]
            + notes + ([secrets] if secrets else [])
        ),
    }


def _validate(command_runner, project_root, sources, updates, environment) -> None:
    _before, model = compose_edit.checked_model(
        project_root, sources, updates,
        compose_edit.only((WORKER,), (CELERY,), variables={"COMPOSER_AGENT_RESTART_SERVICES"}),
        environment=environment, command_runner=command_runner,
    )
    services = model.get("services") if isinstance(model.get("services"), dict) else {}
    worker = services.get(WORKER)
    if not isinstance(worker, dict):
        raise WorkerMigrationError("The migrated Compose configuration has no worker service.")
    command = worker.get("command")
    command = " ".join(map(str, command)) if isinstance(command, list) else str(command or "")
    if "dlux_worker" not in command:
        raise WorkerMigrationError(
            "Another Compose file overrides the worker command; check it, then run check --fix again."
        )
    celery = services.get(CELERY)
    if isinstance(celery, dict) and celery.get("pre_start"):
        raise WorkerMigrationError(
            "Another Compose file still gives celery init containers; move them to worker by hand."
        )


def migrate(
    project_dir: str,
    compose_files: Sequence[str],
    *,
    environment: Mapping[str, str] | None = None,
    command_runner=None,
) -> Dict[str, Any]:
    command_runner = command_runner or subprocess.run
    project_root = Path(project_dir).resolve()
    sources, updates, notes = _plan(project_root, compose_files)
    result: Dict[str, Any] = {
        "applied": False,
        "files": sorted(str(path.relative_to(project_root)) for path in updates),
        "backup_root": "",
        "notes": notes,
    }
    if not updates:
        return result
    ensure_writable(project_root, updates)
    if not shutil.which("docker"):
        raise WorkerMigrationError("Docker is required to validate the migrated Compose configuration.")
    _validate(command_runner, project_root, sources, updates, environment)

    archive = _archive_root(project_root)
    result["backup_root"] = str(archive)
    write_updates(project_root, updates, archive / "worker-migration")
    result["applied"] = True
    return result
