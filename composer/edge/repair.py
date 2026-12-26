"""What the two choices need changed in a project, for check and for real: validated, archived, and caddy recreated."""

from __future__ import annotations

import shutil
import subprocess
from pathlib import Path
from typing import Any, Dict, List, Mapping, Sequence

from .. import compose_edit
from ..safe_files import make_stack_dirs, read_stack_text
from ..stack_cleanup import (
    _active_proxy_mounts, _archive_root, _compose_args, _compose_model, _project_file, _run, _running_services,
    _stage_candidate, _validate_proxy_candidates, StackCleanupError,
)
from ..stack_schema import ensure_writable, preview_diff, write_updates
from ..worker_migration import _span
from .caddy_service import EdgeError, ENVIRONMENT, migrate_compose, SERVICE
from .caddyfile_switch import migrate_caddyfile
from .https_choice import read

CADDYFILE = Path(".proxy") / "Caddyfile"
#: Missing is as good as empty: Docker creates the mounted folder, and the Caddyfile's import may match nothing.
#: A checkout has it missing when nobody added a site, because git keeps no empty folder.
SITES = Path(".proxy") / "sites"


def _plan(project_root: Path, compose_files: Sequence[str], environment: Mapping[str, Any], strict: bool):
    """``(sources, updates, why not)``."""
    choice = read(environment)
    sources: List[Path] = []
    for value in compose_files:
        try:
            sources.append(_project_file(project_root, value))
        except StackCleanupError:
            if strict:
                raise
    updates: Dict[Path, str] = {}
    if not choice["wanted"] or choice["problems"]:
        return sources, updates, "; ".join(choice["problems"])
    defining = next((path for path in sources if _span(read_stack_text(path), SERVICE) is not None
                     and "ports" in read_stack_text(path)[slice(*_span(read_stack_text(path), SERVICE))]), None)
    if defining is None:
        return sources, updates, "The stack has no caddy service that publishes a port."
    try:
        text = read_stack_text(defining)
        candidate = migrate_compose(text, secure=choice["secure"], bind=bool(choice["bind"]))
        if candidate != text:
            updates[defining] = candidate
        if choice["secure"]:
            path = (project_root / CADDYFILE).resolve()
            if not path.is_file():
                raise EdgeError(f"There is no {CADDYFILE}.")
            text = read_stack_text(path)
            candidate = migrate_caddyfile(text)
            if candidate != text:
                updates[path] = candidate
    except EdgeError as exc:
        return sources, {}, str(exc)
    return sources, updates, ""


def inspect(project_root, compose_files: Sequence[str], environment: Mapping[str, Any]) -> Dict[str, Any]:
    """The choices, what ``migrate`` would change, and why it cannot. Writes nothing."""
    root = Path(project_root).resolve()
    _sources, updates, blocked = _plan(root, compose_files, environment, strict=False)
    return {
        **read(environment),
        "files": sorted(str(path.relative_to(root)) for path in updates),
        "diff": preview_diff(root, updates) if updates else "",
        "blocked": blocked,
    }


def _only_caddy(change) -> bool:
    """Caddy's ports, its ``.proxy/sites`` mount and the HTTPS variables."""
    path = change[0]
    if len(path) >= 3 and path[:2] == ("services", SERVICE) and path[2] in ("ports", "volumes"):
        return True
    return compose_edit.variable(change)[1] in {key for key, _value in ENVIRONMENT} and path[1] == SERVICE


def migrate(
    project_root,
    compose_files: Sequence[str],
    environment: Mapping[str, Any],
    *,
    command_runner=None,
    recreate: bool = True,
) -> Dict[str, Any]:
    command_runner = command_runner or subprocess.run
    root = Path(project_root).resolve()
    sources, updates, blocked = _plan(root, compose_files, environment, strict=True)
    if blocked:
        raise EdgeError(blocked)
    result: Dict[str, Any] = {
        "applied": False,
        "files": sorted(str(path.relative_to(root)) for path in updates),
        "backup_root": "",
        "recreated": [],
    }
    if not updates:
        return result
    ensure_writable(root, updates)
    if not shutil.which("docker"):
        raise EdgeError("Docker is required to validate the updated proxy configuration.")
    if read(environment)["secure"]:
        # Docker would create a missing bind folder as root.
        make_stack_dirs(root / SITES, root)
    caddyfile = (root / CADDYFILE).resolve()
    staged: Dict[Path, Path] = {}
    try:
        for path in sources:
            if path in updates:
                staged[path] = _stage_candidate(path, updates[path])
        candidates = [staged.get(path, path) for path in sources]
        model = _compose_model(command_runner, root, candidates, environment, "The updated Compose configuration")
        if any(path in updates for path in sources):
            compose_edit.compare(
                _compose_model(command_runner, root, sources, environment, "The Compose configuration as it is"),
                model, _only_caddy,
            )
        if caddyfile.is_file():
            proxy = {caddyfile: updates.get(caddyfile) or read_stack_text(caddyfile)}
            mounts = [mount for mount in _active_proxy_mounts(model, root, proxy) if mount[0] == SERVICE]
            if mounts:
                staged[caddyfile] = _stage_candidate(caddyfile, proxy[caddyfile])
                _validate_proxy_candidates(command_runner, root, candidates, environment, mounts, staged)
    finally:
        for candidate in staged.values():
            if candidate.exists():
                candidate.unlink()
    archive = _archive_root(root)
    result["backup_root"] = str(archive)
    write_updates(root, updates, archive / "https")
    if recreate and SERVICE in _running_services(command_runner, root, sources, environment):
        outcome = _run(
            command_runner, _compose_args(root, sources, "up", "-d", "--no-deps", "--force-recreate", SERVICE),
            root, environment,
        )
        if outcome.returncode != 0:
            detail = str(outcome.stderr or outcome.stdout or "").strip()[:500]
            raise EdgeError(f"Could not recreate {SERVICE}; restore from {archive}: {detail}")
        result["recreated"].append(SERVICE)
    result["applied"] = True
    return result
