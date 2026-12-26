"""The stack's state for check, the preview with the password masked, and the rewrite: the resolved stack is checked, the original archived, and the three services recreated."""

from __future__ import annotations

import re
import shutil
import subprocess
from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple

from .. import compose_edit
from ..safe_files import read_stack_text
from ..stack_cleanup import (
    _archive_root, _compose_args, _compose_model, _project_file, _run, _running_services, _stage_candidate,
    StackCleanupError,
)
from ..stack_schema import preview_diff, write_updates
from ..worker_migration import _span
from .compose_blocks import _content, _scalar, SERVICE
from .shared_settings import (
    _PASSWORD_REFERENCE, classify, LEGACY, MANAGED_KEYS, migrate_compose, NO_SERVICE, PASSWORD, PASSWORD_SET,
    RelayEnvError, SHARED_KEYS,
)

RECREATE = ("web", "worker", SERVICE)
READERS = ("web", "worker")
_PASSWORD_LINE = re.compile(r"""^([+\- ][ \t]*(?:-[ \t]*)?["']?SMTP_RELAY_PASSWORD["']?[ \t]*[:=][ \t]*)(.*)$""")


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


def _defining(sources: Sequence[Path]) -> Tuple[Optional[Path], Dict[str, Any]]:
    """The compose file that defines the relay service, and its state."""
    for path in sources:
        text = read_stack_text(path)
        if _span(text, SERVICE) is None:
            continue
        state = classify(text)
        if state["state"] != NO_SERVICE:
            return path, state
    return None, {"state": NO_SERVICE, "pending": [], "details": [], "shared_password": False}


def _plan(project_root: Path, compose_files: Sequence[str], strict: bool = True):
    """``(sources, defining file, state, updates)``."""
    project_root = Path(project_root).resolve()
    sources = _sources(project_root, compose_files, strict)
    defining, state = _defining(sources)
    updates: Dict[Path, str] = {}
    if defining is not None and state["state"] == LEGACY:
        updates[defining] = migrate_compose(read_stack_text(defining))
    return sources, defining, state, updates


def inspect(project_root: Path, compose_files: Sequence[str]) -> Dict[str, Any]:
    """The stack's state for ``check``. Reads compose files only; writes nothing."""
    project_root = Path(project_root).resolve()
    _sources_, defining, state, updates = _plan(project_root, compose_files, strict=False)
    return {
        **state,
        "compose_file": str(defining.relative_to(project_root)) if defining else "",
        "files": sorted(str(path.relative_to(project_root)) for path in updates),
    }


def _mask_password(diff: str) -> str:
    """The diff with any ``SMTP_RELAY_PASSWORD`` value other than the plain reference hidden."""
    masked = []
    for line in diff.splitlines(keepends=True):
        body = _content(line)
        match = _PASSWORD_LINE.match(body)
        if match:
            raw = match.group(2)
            value = raw.strip().strip("'\"") if match.group(1).rstrip().endswith("=") else _scalar(raw)
            if not _PASSWORD_REFERENCE.match(value or ""):
                line = f"{match.group(1)}[hidden]{line[len(body):]}"
        masked.append(line)
    return "".join(masked)


def preview(project_dir: str, compose_files: Sequence[str]) -> Dict[str, Any]:
    """What ``migrate`` would change, as a unified diff. Writes nothing."""
    project_root = Path(project_dir).resolve()
    _sources_, _defining_, _state, updates = _plan(project_root, compose_files, strict=False)
    if not updates:
        return {"files": [], "diff": "", "note": ""}
    return {
        "files": sorted(str(path.relative_to(project_root)) for path in updates),
        "diff": _mask_password(preview_diff(project_root, updates)),
        "note": (
            "web and worker receive the SMTP relay's host, port, encryption and user, so DjangoLux's Email step "
            "can show them, and the relay its certificate settings (SMTP_RELAY_TLS_VERIFY, SMTP_RELAY_CA_FILE); "
            "the password stays on smtp-relay and web only learns whether one is set. The Compose configuration "
            "is validated first; running web, worker and smtp-relay are then recreated so they read it."
        ),
    }


def _environment(model: Mapping[str, Any], service: str) -> Optional[Dict[str, Any]]:
    services = model.get("services") if isinstance(model.get("services"), dict) else {}
    spec = services.get(service)
    if not isinstance(spec, dict):
        return None
    environment = spec.get("environment")
    if isinstance(environment, dict):
        return environment
    if isinstance(environment, list):
        pairs = (str(item).split("=", 1) for item in environment)
        return {pair[0]: (pair[1] if len(pair) > 1 else None) for pair in pairs}
    return {}


def _check_model(model: Mapping[str, Any]) -> None:
    """Refuse a candidate where web would not see what the relay uses, or anyone else gets the password."""
    services = model.get("services") if isinstance(model.get("services"), dict) else {}
    leaking = sorted(
        name for name in services
        if name != SERVICE and PASSWORD in (_environment(model, name) or {})
    )
    if leaking:
        raise RelayEnvError(
            "SMTP_RELAY_PASSWORD would reach " + ", ".join(leaking)
            + "; it must reach smtp-relay only. Remove it there by hand."
        )
    relay = _environment(model, SERVICE) or {}
    readers = [name for name in READERS if name in services]
    for name in readers:
        environment = _environment(model, name) or {}
        differ = [key for key in SHARED_KEYS if str(environment.get(key) or "") != str(relay.get(key) or "")]
        has_password = bool(relay.get(PASSWORD))
        if PASSWORD_SET not in environment or (str(environment.get(PASSWORD_SET) or "") == "yes") != has_password:
            differ.append(PASSWORD_SET)
        if differ:
            raise RelayEnvError(
                f"Another Compose file gives {name} different SMTP relay settings from smtp-relay "
                f"({', '.join(differ)}); share them by hand."
            )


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
    sources, _defining_, _state, updates = _plan(project_root, compose_files)
    result: Dict[str, Any] = {
        "applied": False,
        "files": sorted(str(path.relative_to(project_root)) for path in updates),
        "backup_root": "",
        "recreated": [],
    }
    if not updates:
        return result
    if not shutil.which("docker"):
        raise RelayEnvError("Docker is required to validate the updated Compose configuration.")

    staged: Dict[Path, Path] = {}
    try:
        for path in sources:
            if path in updates:
                staged[path] = _stage_candidate(path, updates[path])
        candidates = [staged.get(path, path) for path in sources]
        model = _compose_model(
            command_runner, project_root, candidates, environment, "The updated Compose configuration"
        )
        _check_model(model)
        compose_edit.compare(
            _compose_model(command_runner, project_root, sources, environment, "The Compose configuration as it is"),
            model, compose_edit.variables_only(MANAGED_KEYS),
        )
    finally:
        for candidate in staged.values():
            if candidate.exists():
                candidate.unlink()

    archive = _archive_root(project_root)
    result["backup_root"] = str(archive)
    write_updates(project_root, updates, archive / "relay-env")

    services = model.get("services") if isinstance(model.get("services"), dict) else {}
    running = _running_services(command_runner, project_root, sources, environment) if recreate else ()
    recreate = [name for name in RECREATE if name in services and name in running]
    if recreate:
        outcome = _run(
            command_runner,
            _compose_args(project_root, sources, "up", "-d", "--no-deps", "--force-recreate", *recreate),
            project_root,
            environment,
        )
        if outcome.returncode != 0:
            detail = str(outcome.stderr or outcome.stdout or "").strip()[:500]
            raise RelayEnvError(f"Could not recreate {', '.join(recreate)}; restore from {archive}: {detail}")
        result["recreated"] = recreate
    result["applied"] = True
    return result
