"""Runs docker compose for a repair: the resolved model, its volumes and the services that run."""

import json
from pathlib import Path
from typing import Any, Dict, Mapping, Sequence

from .service_blocks import StackCleanupError


def _compose_args(project_root: Path, compose_files: Sequence[Path], *action: str) -> list[str]:
    args = ["docker", "compose", "--project-directory", str(project_root)]
    for path in compose_files:
        args.extend(["-f", str(path)])
    args.extend(action)
    return args


def _run(
    command_runner,
    args: Sequence[str],
    project_root: Path,
    environment: Mapping[str, str] | None,
):
    try:
        return command_runner(
            list(args),
            cwd=str(project_root),
            check=False,
            capture_output=True,
            text=True,
            env=dict(environment) if environment is not None else None,
        )
    except OSError as exc:
        raise StackCleanupError(f"Could not execute {' '.join(args[:3])}: {exc}") from exc


def _compose_model(
    command_runner,
    project_root: Path,
    compose_files: Sequence[Path],
    environment: Mapping[str, str] | None,
    context: str,
) -> Dict[str, Any]:
    result = _run(
        command_runner,
        _compose_args(project_root, compose_files, "config", "--format", "json"),
        project_root,
        environment,
    )
    if result.returncode != 0:
        detail = str(result.stderr or "").strip()[:1000]
        suffix = f": {detail}" if detail else ""
        raise StackCleanupError(f"{context} failed docker compose config{suffix}")
    try:
        payload = json.loads(result.stdout or "")
    except (TypeError, ValueError) as exc:
        raise StackCleanupError(f"{context} returned invalid Compose JSON.") from exc
    if not isinstance(payload, dict):
        raise StackCleanupError(f"{context} returned an invalid Compose model.")
    return payload


def _declared_volumes(model: Mapping[str, Any]) -> Dict[str, str]:
    declared = model.get("volumes")
    if not isinstance(declared, dict):
        return {}
    result = {}
    for logical_name, definition in declared.items():
        runtime_name = definition.get("name") if isinstance(definition, dict) else ""
        result[str(logical_name)] = str(runtime_name or logical_name)
    return result


def _existing_docker_volumes(
    command_runner,
    project_root: Path,
    environment: Mapping[str, str] | None,
) -> set[str]:
    result = _run(
        command_runner,
        ["docker", "volume", "ls", "--format", "{{.Name}}"],
        project_root,
        environment,
    )
    if result.returncode != 0:
        detail = str(result.stderr or "").strip()[:1000]
        suffix = f": {detail}" if detail else ""
        raise StackCleanupError(f"Could not inspect Docker volumes{suffix}")
    return {line.strip() for line in str(result.stdout or "").splitlines() if line.strip()}


def _running_services(
    command_runner,
    project_root: Path,
    compose_files: Sequence[Path],
    environment: Mapping[str, str] | None,
) -> set[str]:
    result = _run(
        command_runner,
        _compose_args(
            project_root,
            compose_files,
            "ps",
            "--services",
            "--status",
            "running",
        ),
        project_root,
        environment,
    )
    if result.returncode != 0:
        detail = str(result.stderr or "").strip()[:1000]
        suffix = f": {detail}" if detail else ""
        raise StackCleanupError(f"Could not inspect running proxy services{suffix}")
    return {line.strip() for line in str(result.stdout or "").splitlines() if line.strip()}
