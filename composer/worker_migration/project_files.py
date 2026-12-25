"""What the project's files say: the base Compose file and its development override, the DjangoLux version it requires, whether a service already runs dlux_worker, and what is left of stack schemas 2 to 4."""

from __future__ import annotations

import re
from pathlib import Path
from typing import Optional, Sequence, Tuple

from .. import maintenance_migration, media_migration
from ..safe_files import read_stack_text
from ..stack_cleanup import _project_file
from .service_entries import WorkerMigrationError

#: The first DjangoLux with ``manage.py dlux_worker``.
WORKER_FLOOR = (1, 16, 0)
DEV_OVERRIDE = "compose.dev.yml"

_REQUIREMENT = re.compile(
    r"django-lux(?:\[[^\]]+\])?\s*(?:==|>=|~=)\s*[\"']?(\d+)\.(\d+)(?:\.(\d+))?", re.IGNORECASE
)


def declared_dlux(project_root: Path) -> Optional[Tuple[int, int, int]]:
    """The highest DjangoLux floor the project's requirements name, or None."""
    found = []
    for name in ("requirements.txt", "pyproject.toml"):
        try:
            text = read_stack_text(project_root / name)
        except OSError:
            continue
        found += [tuple(int(part or 0) for part in match) for match in _REQUIREMENT.findall(text)]
    return max(found) if found else None


def runs_dlux_worker(project_root: Path, compose_files: Sequence[str]) -> bool:
    """Does a Compose file start ``dlux_worker``? A project's own service can be called ``worker`` too."""
    paths = [Path(project_root) / value for value in compose_files]
    return any(re.search(r"(?m)^[^#\n]*\bdlux_worker\b", read_stack_text(path)) for path in paths if path.is_file())


def older_layout(project_root: Path, compose_files: Sequence[str], contents: str) -> str:
    """Why the stack does not meet stack schemas 2-4, or ``""`` when it does."""
    from ..agent_installer import _runtime_migration_floor

    if _runtime_migration_floor(contents) != (0, 0, 0):
        return "it still runs the retired tools/ runtime modules (stack schema 2)"
    if maintenance_migration.inspect(project_root, compose_files)["legacy"]:
        return "the proxy still serves the project's maintenance page (stack schema 3)"
    media = media_migration.inspect(project_root, compose_files)
    if media["exposed"]:
        return "the proxy still serves stored files without authorization (stack schema 4)"
    if media["custom"]:
        return "the proxy has its own /media/ rules, which Composer cannot verify (stack schema 4)"
    return ""


def _sources(project_root: Path, compose_files: Sequence[str]) -> Tuple[Path, Optional[Path]]:
    paths = [_project_file(project_root, value) for value in compose_files]
    dev = next((path for path in paths if path.name == DEV_OVERRIDE), None)
    base = next((path for path in paths if path != dev), None)
    if base is None:
        raise WorkerMigrationError("No base Compose file to add the worker service to.")
    return base, dev
