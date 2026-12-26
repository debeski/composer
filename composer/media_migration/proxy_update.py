"""Writes a proxy rewrite: validated in the proxy's own image, the originals archived, the proxy recreated. The send-files step uses it too."""

from __future__ import annotations

import shutil
import subprocess
from pathlib import Path
from typing import Any, Dict, Mapping, Sequence

from .. import compose_edit
from ..stack_cleanup import (
    _active_proxy_mounts, _archive_root, _compose_args, _compose_model, _run, _running_services,
    _validate_proxy_candidates, StackCleanupError,
)
from ..stack_schema import ensure_writable, line_ending, secrets_file, write_updates


def apply_proxy_updates(
    project_root: Path,
    sources: Sequence[Path],
    updates: Mapping[Path, str],
    *,
    archive_name: str,
    environment: Mapping[str, str] | None = None,
    command_runner=subprocess.run,
    recreate: bool = True,
) -> Dict[str, Any]:
    """Write a proxy rewrite: validated in the proxy's own image, the originals archived, the proxy recreated."""
    result: Dict[str, Any] = {
        "applied": False,
        "files": sorted(str(path.relative_to(project_root)) for path in updates),
        "backup_root": "",
        "recreated": [],
    }
    if not updates:
        return result
    ensure_writable(project_root, updates)
    if not shutil.which("docker"):
        raise StackCleanupError("Docker is required to validate the migrated proxy configuration.")

    if any(path in updates for path in sources):
        model, _after = compose_edit.checked_model(
            project_root, sources, updates, compose_edit.only(), environment=environment, command_runner=command_runner,
        )
    else:
        model = _compose_model(command_runner, project_root, sources, environment, "Original configuration")
    secrets = secrets_file(project_root)
    proxy_updates = {
        path: text for path, text in updates.items() if path not in sources and path != secrets
    }
    mounts = _active_proxy_mounts(model, project_root, proxy_updates)
    staged: Dict[Path, Path] = {}
    try:
        for path, text in proxy_updates.items():
            candidate = path.with_name(f".{path.name}.composer-media.tmp")
            candidate.write_text(text, encoding="utf-8", newline=line_ending(path))
            staged[path] = candidate
        _validate_proxy_candidates(command_runner, project_root, sources, environment, mounts, staged)
    finally:
        for candidate in staged.values():
            if candidate.exists():
                candidate.unlink()

    archive = _archive_root(project_root)
    result["backup_root"] = str(archive)
    write_updates(project_root, updates, archive / archive_name)

    running = _running_services(command_runner, project_root, sources, environment) if recreate else ()
    services = model.get("services") if isinstance(model.get("services"), dict) else {}
    for service in ("caddy", "nginx"):
        if service not in running or service not in services:
            continue
        outcome = _run(
            command_runner,
            _compose_args(project_root, sources, "up", "-d", "--no-deps", "--force-recreate", service),
            project_root,
            environment,
        )
        if outcome.returncode != 0:
            detail = str(outcome.stderr or outcome.stdout or "").strip()[:500]
            raise StackCleanupError(f"Could not recreate {service}; restore from {archive}: {detail}")
        result["recreated"].append(service)
    result["applied"] = True
    return result
