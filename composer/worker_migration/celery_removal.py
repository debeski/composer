"""Removes celery from the Compose files once worker exists. A project image without Celery (Decrees 2.2) cannot run it: the container crash-loops for good."""

from __future__ import annotations

import shutil
import subprocess
from pathlib import Path
from typing import Any, Dict, Mapping, Sequence

from .. import compose_edit
from ..safe_files import read_stack_text
from ..stack_cleanup import _archive_root
from ..stack_schema import ensure_writable, preview_diff, write_updates
from .project_files import _sources, DEV_OVERRIDE
from .service_entries import _services, CELERY, WORKER, WorkerMigrationError
from .worker_service import _RESTART_ENV, migrate_dev_override


# --- Retiring celery ----------------------------------------------------------
# Schema 5 keeps celery for the project's own tasks. A project image without
# Celery (Decrees 2.2) cannot run it: the container crash-loops for good. Once
# worker exists, ``check --fix`` removes celery from the Compose files instead.


def without_celery(contents: str) -> str:
    """``contents`` without the celery service block or its restart-list entry."""
    from ..stack_cleanup import remove_obsolete_service_blocks

    updated, _removed = remove_obsolete_service_blocks(contents, {CELERY})

    def drop(match):
        names = [name.strip() for name in match.group(3).split(",") if name.strip()]
        if CELERY not in names:
            return match.group(0)
        quote = match.group(2)
        return f"{match.group(1)}{quote}{','.join(name for name in names if name != CELERY)}{quote}"

    return _RESTART_ENV.sub(drop, updated)


def _celery_plan(project_root: Path, compose_files: Sequence[str]):
    """``(sources, updates)``: celery dropped from the base file and any development override."""
    base, dev = _sources(project_root, compose_files)
    sources = [base] + ([dev] if dev else [])
    base_services = _services(read_stack_text(base))
    if WORKER not in base_services or CELERY not in base_services:
        return sources, {}
    # compose.dev.yml loses its celery override even when this run is not -d:
    # an override for a service the base file no longer has would break -d.
    paths = list(sources)
    dev_file = (project_root / DEV_OVERRIDE).resolve()
    if dev_file.is_file() and dev_file not in paths:
        paths.append(dev_file)
    updates: Dict[Path, str] = {}
    for path in paths:
        text = read_stack_text(path)
        # A development override of celery alone carries the settings worker
        # needs too (platform, URLs): it moves to worker rather than going.
        updated = without_celery(migrate_dev_override(text) if path != base else text)
        if updated != text:
            updates[path] = updated
    return sources, updates


def celery_removal_preview(project_dir: str, compose_files: Sequence[str]) -> Dict[str, Any]:
    project_root = Path(project_dir).resolve()
    _sources_, updates = _celery_plan(project_root, compose_files)
    return {
        "files": sorted(str(path.relative_to(project_root)) for path in updates),
        "diff": preview_diff(project_root, updates),
    }


def retire_celery(
    project_dir: str,
    compose_files: Sequence[str],
    *,
    environment: Mapping[str, str] | None = None,
    command_runner=None,
) -> Dict[str, Any]:
    """Remove celery: validated, the originals archived, its container removed, then written.

    Volumes and the worker service are untouched. Restoring the archived files
    brings celery back.
    """
    from ..stack_cleanup import _compose_args, _run

    command_runner = command_runner or subprocess.run
    project_root = Path(project_dir).resolve()
    sources, updates = _celery_plan(project_root, compose_files)
    result: Dict[str, Any] = {
        "applied": False,
        "files": sorted(str(path.relative_to(project_root)) for path in updates),
        "backup_root": "",
    }
    if not updates:
        return result
    ensure_writable(project_root, updates)
    if not shutil.which("docker"):
        raise WorkerMigrationError("Docker is required to validate the Compose configuration without celery.")
    _before, model = compose_edit.checked_model(
        project_root, sources, updates,
        compose_edit.only((WORKER,), (CELERY,), variables={"COMPOSER_AGENT_RESTART_SERVICES"}),
        environment=environment, command_runner=command_runner,
    )
    services = model.get("services") if isinstance(model.get("services"), dict) else {}
    if CELERY in services:
        raise WorkerMigrationError("Another Compose file still defines celery; remove it there by hand.")
    if WORKER not in services:
        raise WorkerMigrationError("The Compose configuration without celery has no worker service.")
    removal = _run(
        command_runner, _compose_args(project_root, sources, "rm", "-s", "-f", CELERY), project_root, environment
    )
    if removal.returncode != 0:
        detail = str(removal.stderr or removal.stdout or "").strip()[:500]
        raise WorkerMigrationError(f"Could not remove the celery container; nothing was changed: {detail}")
    archive = _archive_root(project_root)
    result["backup_root"] = str(archive)
    write_updates(project_root, updates, archive / "celery-removal")
    result["applied"] = True
    return result
