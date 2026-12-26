"""Runs one transform on the project's Compose file: dry run and diff, then on apply validation, removal of dropped containers, archive and write."""

import difflib
import json
import re
import shutil
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, Mapping, Optional

from .. import safe_files
from ..safe_files import read_stack_text
from ..stack_schema import ensure_writable
from .agent_secrets import _with_agent_secrets_hidden
from .compose_blocks import _service_names, AgentInstallError
from .dlux_version import _dlux_readiness_warning
from .topology_transforms import _transform_compose, _transform_to_hardened, _transform_to_installed


def _backup_root(project_root: Path) -> Path:
    base = project_root / ".xclude" / "dlux-agent-bootstrap"
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    destination = base / stamp
    suffix = 1
    while destination.exists():
        suffix += 1
        destination = base / f"{stamp}-{suffix}"
    return destination


def _archive_compose(project_root: Path, compose_path: Path) -> Path:
    """Archive ``compose_path`` under a new backup root, and return that."""
    backup_root = _backup_root(project_root)
    safe_files.archive_stack_file(
        compose_path, backup_root / compose_path.relative_to(project_root), root=project_root
    )
    return backup_root


def _write_compose(project_root: Path, compose_path: Path, contents: str) -> Path:
    """Archive ``compose_path``, then rewrite it in place; return the backup root."""
    backup_root = _archive_compose(project_root, compose_path)
    safe_files.rewrite_stack_file(compose_path, contents, root=project_root)
    return backup_root


def _selected_compose_path(project_dir: str, compose_file: str) -> tuple[Path, str, Path]:
    project_root = Path(project_dir).resolve()
    selected_file = compose_file or (
        "compose.yml" if (project_root / "compose.yml").is_file() else "docker-compose.yml"
    )
    compose_path = (project_root / selected_file).resolve()
    if not compose_path.is_relative_to(project_root) or not compose_path.is_file():
        raise AgentInstallError("The selected Compose file must exist inside the project directory.")
    return project_root, selected_file, compose_path


#: What the generated-block migrations may change on a service that is not one of Composer's.
_MIGRATED_KEYS = ("command", "depends_on", "entrypoint", "networks", "post_start", "pre_start", "volumes")
_MIGRATED_SERVICES = frozenset({
    "composer-agent", "composer-executor", "composer-updater", "dlux-updater", "docker-proxy", "docker-socket-proxy",
})


def _migration_change(change) -> bool:
    """Is this difference in the resolved stack one a generated-block migration means to make?"""
    from .. import compose_edit

    path = change[0]
    if path[:1] in (("networks",), ("volumes",)):
        return len(path) <= 2
    if path[:1] != ("services",) or len(path) < 2:
        return False
    if path[1] in _MIGRATED_SERVICES:
        return True
    if len(path) >= 4 and path[2] == "labels":
        return path[3].startswith("org.dlux.")
    if len(path) == 3 and path[2] in ("labels", "environment"):
        given = [side for side in change[1:] if isinstance(side, Mapping)]
        ours = ("org.dlux.",) if path[2] == "labels" else ("DLUX_", "COMPOSER_")
        return bool(given) and all(str(key).startswith(ours) for side in given for key in side)
    service, name = compose_edit.variable(change)
    if service and name:
        return name.startswith(("DLUX_", "COMPOSER_"))
    return len(path) >= 3 and path[2] in _MIGRATED_KEYS


def _resolved(command_runner, project_root: Path, contents: str, *, base: Optional[Path] = None) -> Dict[str, Any]:
    """The stack ``contents`` resolves to (over ``base``, when given). Raises when Compose refuses it."""
    result = command_runner(
        ["docker", "compose", "--project-directory", str(project_root),
         *(["-f", str(base)] if base else []), "-f", "-", "config", "--format", "json"],
        cwd=str(project_root),
        check=False,
        capture_output=True,
        text=True,
        input=contents,
    )
    if result.returncode != 0:
        detail = str(result.stderr or "").strip()[:1000]
        raise AgentInstallError(
            "docker compose config failed" + (" for the dev override" if base else "")
            + "; no project files were changed" + (f": {detail}" if detail else "")
        )
    try:
        model = json.loads(result.stdout or "")
    except (TypeError, ValueError):
        model = None
    if not isinstance(model, dict):
        raise AgentInstallError("docker compose config gave no readable configuration; no project files were changed")
    return model


def _validate_migration(command_runner, project_root: Path, contents: str, updated: str, *, base=None) -> None:
    """The new file resolves, and differs from the old one only where the migration means it to."""
    from .. import compose_edit

    after = _resolved(command_runner, project_root, updated, base=base)
    if updated != contents:
        before = _resolved(command_runner, project_root, contents, base=base)
        try:
            compose_edit.compare(before, after, _migration_change)
        except compose_edit.StackCleanupError as exc:
            raise AgentInstallError(str(exc)) from exc


def _apply_stack_migration(
    project_dir: str,
    *,
    compose_file: str,
    transform,
    redeploy_command: str,
    apply: bool,
    allow_unverified_dlux: bool,
    include_diff: bool,
    command_runner,
) -> Dict[str, Any]:
    """Shared dry-run-first stack migration: transform the Compose file, and on
    --apply validate with `docker compose config`, back up to .xclude/, and
    rewrite the file in place. Used by both agent enable and executor enable."""
    project_root, selected_file, compose_path = _selected_compose_path(project_dir, compose_file)
    contents = read_stack_text(compose_path)
    name_match = re.search(r"(?m)^name:\s*([A-Za-z0-9_-]+)\s*$", contents)
    if not name_match:
        raise AgentInstallError("Could not determine the generated Compose project name.")
    if transform in (_transform_compose, _transform_to_hardened, _transform_to_installed):
        transform = _with_agent_secrets_hidden(transform, project_root)
    updated = transform(contents, name_match.group(1))
    changed = [str(compose_path.relative_to(project_root))] if updated != contents else []
    warning, blocking = _dlux_readiness_warning(project_root) if changed else ("", False)
    result: Dict[str, Any] = {
        "applied": False,
        "files": changed,
        "command": redeploy_command if changed else "",
        "backup_root": "",
        "warnings": [warning] if warning else [],
    }
    if include_diff and changed:
        result["diff"] = "".join(
            difflib.unified_diff(
                contents.splitlines(keepends=True),
                updated.splitlines(keepends=True),
                fromfile=f"a/{selected_file}",
                tofile=f"b/{selected_file}",
            )
        )
    if not apply:
        return result
    if warning and blocking and not allow_unverified_dlux:
        raise AgentInstallError(f"{warning} Upgrade DjangoLux first or pass --allow-unverified-dlux.")
    safe_files.ensure_utf8([compose_path])
    if changed:
        ensure_writable(project_root, [compose_path])
    if not shutil.which("docker"):
        raise AgentInstallError("Docker is required to validate the generated Compose configuration.")
    probe = command_runner(
        ["docker", "compose", "version"],
        cwd=str(project_root),
        check=False,
        capture_output=True,
        text=True,
    )
    if probe.returncode != 0:
        raise AgentInstallError("Docker Compose v2 is required to apply the stack migration.")
    _validate_migration(command_runner, project_root, contents, updated)
    dropped = sorted(_service_names(contents) - _service_names(updated)) if changed else []
    if changed:
        # The archive first: a folder or disk that cannot take it stops the command while everything still runs.
        backup_root = _archive_compose(project_root, compose_path)
        if dropped:
            _remove_service_containers(project_root, compose_path, name_match.group(1), dropped, command_runner)
        safe_files.rewrite_stack_file(compose_path, updated, root=project_root)
        result["backup_root"] = str(backup_root)
    result["applied"] = True
    return result


def _remove_service_containers(
    project_root: Path, compose_path: Path, project: str, services, command_runner
) -> None:
    """Stop and remove the containers of services the transform drops, before the file loses them.

    A deploy does not remove orphans: a docker-socket-proxy left running would
    stay reachable from the agent on docker_proxy, docker.sock and all, and a
    retired dlux-updater or composer-updater would keep running its old loop.
    Removed while the file still defines them, as Compose can only name a
    service it knows; volumes are kept. On failure nothing is written.
    """
    removal = command_runner(
        ["docker", "compose", "--project-directory", str(project_root), "-p", project,
         "-f", str(compose_path), "rm", "-s", "-f", *services],
        cwd=str(project_root),
        check=False,
        capture_output=True,
        text=True,
    )
    if removal.returncode != 0:
        detail = str(removal.stderr or removal.stdout or "").strip()[:500]
        suffix = f": {detail}" if detail else ""
        noun = "container" if len(services) == 1 else "containers"
        raise AgentInstallError(
            f"Could not remove the {', '.join(services)} {noun}; no project files were changed{suffix}"
        )
