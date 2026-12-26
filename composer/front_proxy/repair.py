"""The stack's state for check, the preview of the rewrite, and the rewrite itself: validated, archived, and caddy recreated."""

from __future__ import annotations

import shutil
import subprocess
from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple

from .. import compose_edit
from ..safe_files import read_stack_text
from ..stack_cleanup import (
    _active_proxy_mounts, _archive_root, _compose_args, _compose_model, _project_file, _run, _running_services,
    _stage_candidate, _validate_proxy_candidates, StackCleanupError,
)
from ..stack_schema import ensure_writable, preview_diff, write_updates
from ..worker_migration import _span
from .managed_lines import (
    ABSENT, add_compose_variable, classify_caddyfile, COMPOSE_VALUE, compose_value, CUSTOM, FrontProxyError, LEGACY,
    MANAGED, migrate_caddyfile, MISSING, NO_SERVICE, PASSED, SERVICE,
)
from .proxy_setting import blocked_reason, parse_ranges, published_port, read_setting, VARIABLE

CADDYFILE = Path(".proxy") / "Caddyfile"


def _sources(project_root: Path, compose_files: Sequence[str], strict: bool) -> List[Path]:
    if strict:
        return [_project_file(project_root, value) for value in compose_files]
    sources = []
    for value in compose_files:
        try:
            sources.append(_project_file(project_root, value))
        except StackCleanupError:
            continue
    return sources


def _compose_state(sources: Sequence[Path]) -> Tuple[str, Optional[Path]]:
    """``(state, the file that defines caddy)``."""
    defining = []
    values = []
    for path in sources:
        text = read_stack_text(path)
        if _span(text, SERVICE) is None:
            continue
        defining.append(path)
        value = compose_value(text)
        if value is not None:
            values.append(value)
    if not defining:
        return NO_SERVICE, None
    if not values:
        return ABSENT, defining[0]
    return (PASSED if values[-1] == COMPOSE_VALUE else CUSTOM), defining[0]


def _plan(project_root: Path, compose_files: Sequence[str], strict: bool = True):
    """``(sources, updates, notes)``: every rewrite ``migrate`` makes, and what it cannot."""
    project_root = Path(project_root).resolve()
    sources = _sources(project_root, compose_files, strict)
    updates: Dict[Path, str] = {}
    notes: List[str] = []
    caddyfile = project_root / CADDYFILE
    if not caddyfile.is_file():
        return sources, updates, notes
    text = read_stack_text(caddyfile)
    if classify_caddyfile(text) not in (LEGACY, MANAGED):
        return sources, updates, notes
    state, defining = _compose_state(sources)
    if state == NO_SERVICE:
        return sources, updates, notes
    if classify_caddyfile(text) == LEGACY:
        updates[caddyfile.resolve()] = migrate_caddyfile(text)
    if state == ABSENT:
        try:
            updates[defining] = add_compose_variable(read_stack_text(defining))
        except FrontProxyError as exc:
            notes.append(str(exc))
    return sources, updates, notes


def inspect(
    project_root: Path, compose_files: Sequence[str], environ: Optional[Mapping[str, str]] = None
) -> Dict[str, Any]:
    """The stack's state for ``check``. Reads files only; writes nothing."""
    project_root = Path(project_root).resolve()
    caddyfile = project_root / CADDYFILE
    sources, updates, notes = _plan(project_root, compose_files, strict=False)
    compose, defining = _compose_state(sources)
    setting = read_setting(project_root, environ)
    ranges, invalid = parse_ranges(setting["value"]) if setting["set"] else ([], [])
    return {
        "caddyfile": classify_caddyfile(read_stack_text(caddyfile)) if caddyfile.is_file() else MISSING,
        "compose": compose,
        "compose_file": str(defining.relative_to(project_root)) if defining else "",
        **setting,
        "ranges": ranges,
        "invalid": invalid,
        "files": sorted(str(path.relative_to(project_root)) for path in updates),
        "unsupported": " ".join(notes),
        "port": published_port(project_root, environ),
    }


def preview(
    project_dir: str, compose_files: Sequence[str], environ: Optional[Mapping[str, str]] = None
) -> Dict[str, Any]:
    """What ``migrate`` would change, as unified diffs. Writes nothing."""
    project_root = Path(project_dir).resolve()
    _sources_, updates, notes = _plan(project_root, compose_files, strict=False)
    if not updates:
        return {"files": [], "diff": "", "note": " ".join(notes)}
    blocked = blocked_reason(project_root, environ)
    if blocked:
        return {"files": [], "diff": "", "note": blocked}
    return {
        "files": sorted(str(path.relative_to(project_root)) for path in updates),
        "diff": preview_diff(project_root, updates),
        "note": " ".join(
            ["Left unset, DLUX_FRONT_PROXY keeps Caddy trusting every private network. The Compose and Caddy "
             "configuration is validated first; a running caddy is then recreated so it reads them."]
            + notes
        ),
    }


def _passes_variable(model: Mapping[str, Any]) -> bool:
    services = model.get("services") if isinstance(model.get("services"), dict) else {}
    environment = (services.get(SERVICE) or {}).get("environment") if isinstance(services.get(SERVICE), dict) else None
    if isinstance(environment, dict):
        return VARIABLE in environment
    if isinstance(environment, list):
        return any(str(item).split("=", 1)[0] == VARIABLE for item in environment)
    return False


def migrate(
    project_dir: str,
    compose_files: Sequence[str],
    *,
    environment: Mapping[str, str] | None = None,
    command_runner=None,
    recreate: bool = True,
) -> Dict[str, Any]:
    command_runner = command_runner or subprocess.run
    project_root = Path(project_dir).resolve()
    sources, updates, notes = _plan(project_root, compose_files)
    result: Dict[str, Any] = {
        "applied": False,
        "files": sorted(str(path.relative_to(project_root)) for path in updates),
        "backup_root": "",
        "recreated": [],
        "notes": notes,
    }
    if not updates:
        return result
    ensure_writable(project_root, updates)
    blocked = blocked_reason(project_root, environment)
    if blocked:
        raise FrontProxyError(blocked)
    if not shutil.which("docker"):
        raise FrontProxyError("Docker is required to validate the updated proxy configuration.")

    caddyfile = (project_root / CADDYFILE).resolve()
    staged: Dict[Path, Path] = {}
    try:
        for path in sources:
            if path in updates:
                staged[path] = _stage_candidate(path, updates[path])
        candidates = [staged.get(path, path) for path in sources]
        model = _compose_model(
            command_runner, project_root, candidates, environment, "The updated Compose configuration"
        )
        if any(path in updates for path in sources) and not _passes_variable(model):
            raise FrontProxyError(
                "Another Compose file replaces caddy's environment, so it would not receive DLUX_FRONT_PROXY; "
                "add it there by hand."
            )
        if any(path in updates for path in sources):
            compose_edit.compare(
                _compose_model(command_runner, project_root, sources, environment, "The Compose configuration as it is"),
                model, compose_edit.variables_only([VARIABLE], [SERVICE]),
            )
        proxy = {caddyfile: updates.get(caddyfile) or read_stack_text(caddyfile)}
        mounts = [mount for mount in _active_proxy_mounts(model, project_root, proxy) if mount[0] == SERVICE]
        if mounts:
            staged[caddyfile] = _stage_candidate(caddyfile, proxy[caddyfile])
            _validate_proxy_candidates(command_runner, project_root, candidates, environment, mounts, staged)
    finally:
        for candidate in staged.values():
            if candidate.exists():
                candidate.unlink()

    archive = _archive_root(project_root)
    result["backup_root"] = str(archive)
    write_updates(project_root, updates, archive / "front-proxy")

    services = model.get("services") if isinstance(model.get("services"), dict) else {}
    if recreate and SERVICE in services and SERVICE in _running_services(command_runner, project_root, sources, environment):
        outcome = _run(
            command_runner,
            _compose_args(project_root, sources, "up", "-d", "--no-deps", "--force-recreate", SERVICE),
            project_root,
            environment,
        )
        if outcome.returncode != 0:
            detail = str(outcome.stderr or outcome.stdout or "").strip()[:500]
            raise FrontProxyError(f"Could not recreate {SERVICE}; restore from {archive}: {detail}")
        result["recreated"].append(SERVICE)
    result["applied"] = True
    return result
