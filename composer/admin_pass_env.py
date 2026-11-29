"""Pass ``ADMIN_PASS`` with no default, as DjangoLux's scaffold does.

Stacks from older scaffolds pass ``ADMIN_PASS: ${ADMIN_PASS:-admin}`` to web
and worker (web and celery at stack schema 4), so a secrets file that leaves the
key out or empty hands the migrator the published password ``admin``. The
scaffold passes ``${ADMIN_PASS:-}``: the migrator then gets an empty value and
creates no admin account, and the ``admin-pass`` check says how to add one.

``inspect`` names the files and services that still carry the default;
``preview`` and ``migrate`` drop only that default, archive the original under
``.xclude/composer-check/<UTC>/admin-pass/`` and recreate nothing themselves:
``check --fix`` recreates each running service whose resolved definition
changed, which happens only when the secrets file does not set ``ADMIN_PASS``.
Nothing here reads the secrets file.
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any, Dict, List, Sequence

from .stack_cleanup import StackCleanupError, _archive_root, _project_file
from .stack_schema import ensure_writable, preview_diff, write_updates
from .worker_migration import _services, _span

KEY = "ADMIN_PASS"
VALUE = "${ADMIN_PASS:-}"
SHARED_BLOCK = "x-environment"
_DEFAULT = re.compile(
    r"""(?m)^([ \t]+(?:-[ \t]+)?["']?ADMIN_PASS["']?[ \t]*[:=][ \t]*["']?)\$\{ADMIN_PASS:?-admin\}"""
    r"""(?=["']?[ \t]*(?:#[^\n]*)?$)"""
)


def transform(contents: str) -> str:
    """``contents`` with every ``ADMIN_PASS`` default ``admin`` dropped. Idempotent."""
    return _DEFAULT.sub(lambda match: match.group(1) + VALUE, contents)


def carriers(contents: str) -> List[str]:
    """The services (or the shared block) that pass ``ADMIN_PASS`` with the default ``admin``, in file order."""
    spans = []
    for service in _services(contents):
        span = _span(contents, service)
        if span is not None:
            spans.append((span[0], span[1], service))
    found: List[str] = []
    for match in _DEFAULT.finditer(contents):
        owner = next((name for start, end, name in sorted(spans) if start <= match.start() < end), SHARED_BLOCK)
        if owner not in found:
            found.append(owner)
    return found


def _plan(project_root: Path, compose_files: Sequence[str], strict: bool = True) -> Dict[Path, str]:
    updates: Dict[Path, str] = {}
    for value in compose_files:
        try:
            path = _project_file(project_root, value)
        except StackCleanupError:
            if strict:
                raise
            continue
        original = path.read_text(encoding="utf-8")
        candidate = transform(original)
        if candidate != original:
            updates[path] = candidate
    return updates


def inspect(project_root, compose_files: Sequence[str]) -> Dict[str, Any]:
    """``{"files", "services"}`` still passing the default. Reads compose files only."""
    root = Path(project_root).resolve()
    updates = _plan(root, compose_files, strict=False)
    services: List[str] = []
    for path in updates:
        for name in carriers(path.read_text(encoding="utf-8")):
            if name not in services:
                services.append(name)
    return {"files": sorted(str(path.relative_to(root)) for path in updates), "services": services}


def preview(project_root, compose_files: Sequence[str]) -> Dict[str, Any]:
    root = Path(project_root).resolve()
    updates = _plan(root, compose_files, strict=False)
    return {
        "files": sorted(str(path.relative_to(root)) for path in updates),
        "diff": preview_diff(root, updates) if updates else "",
    }


def migrate(project_root, compose_files: Sequence[str]) -> Dict[str, Any]:
    root = Path(project_root).resolve()
    updates = _plan(root, compose_files)
    result: Dict[str, Any] = {
        "applied": False,
        "files": sorted(str(path.relative_to(root)) for path in updates),
        "backup_root": "",
    }
    if not updates:
        return result
    ensure_writable(root, updates)
    archive = _archive_root(root)
    write_updates(root, updates, archive / "admin-pass")
    result["backup_root"] = str(archive)
    result["applied"] = True
    return result
