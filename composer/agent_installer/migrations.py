"""The migrations callers run by name, each one transform given to guarded_apply, and the agent enable and executor enable commands."""

import json
import subprocess
import sys
from typing import Any, Dict

from ..safe_files import read_stack_text
from ..stack_lifecycle import APPLY_COMMAND
from .compose_blocks import _service_names, AgentInstallError
from .guarded_apply import _apply_stack_migration, _selected_compose_path
from .init_containers import _transform_to_init_containers, init_container_host
from .packaged_runtime import _migrate_dlux_updater_command, _runtime_migration_floor
from .service_labels import _ensure_restart_labels, _transform_post_start_to_label
from .topology_transforms import _transform_compose, _transform_to_hardened, _transform_to_installed


def dlux_runtime_migration_floor(project_dir: str = ".", *, compose_file: str = ""):
    _project_root, _selected_file, compose_path = _selected_compose_path(project_dir, compose_file)
    return _runtime_migration_floor(read_stack_text(compose_path))


def enable_agent(
    project_dir: str = ".",
    *,
    compose_file: str = "",
    apply: bool = False,
    allow_unverified_dlux: bool = False,
    include_diff: bool = False,
    command_runner=subprocess.run,
) -> Dict[str, Any]:
    return _apply_stack_migration(
        project_dir,
        compose_file=compose_file,
        transform=_transform_compose,
        redeploy_command=APPLY_COMMAND,
        apply=apply,
        allow_unverified_dlux=allow_unverified_dlux,
        include_diff=include_diff,
        command_runner=command_runner,
    )


def migrate_dlux_init_containers(
    project_dir: str = ".",
    *,
    compose_file: str = "",
    apply: bool = False,
    allow_unverified_dlux: bool = False,
    include_diff: bool = False,
    command_runner=subprocess.run,
) -> Dict[str, Any]:
    """Retire dlux-updater in favour of Compose init containers on worker or celery."""
    _root, _selected, compose_path = _selected_compose_path(project_dir, compose_file)
    host = init_container_host(_service_names(read_stack_text(compose_path)))
    return _apply_stack_migration(
        project_dir,
        compose_file=compose_file,
        transform=_transform_to_init_containers,
        redeploy_command=APPLY_COMMAND,
        apply=apply,
        allow_unverified_dlux=allow_unverified_dlux,
        include_diff=include_diff,
        command_runner=command_runner,
    )


def install_composer_stack(
    project_dir: str = ".",
    *,
    compose_file: str = "",
    apply: bool = False,
    allow_unverified_dlux: bool = False,
    include_diff: bool = False,
    command_runner=subprocess.run,
) -> Dict[str, Any]:
    """Add the hardened Composer trio to a DjangoLux stack that has none.

    Since DjangoLux 1.8.0 the updater hands execution to Composer, so a Composer
    service is required in the deployment, not just on the deploying machine.
    """
    return _apply_stack_migration(
        project_dir,
        compose_file=compose_file,
        transform=_transform_to_installed,
        redeploy_command=APPLY_COMMAND,
        apply=apply,
        allow_unverified_dlux=allow_unverified_dlux,
        include_diff=include_diff,
        command_runner=command_runner,
    )


def enable_executor(
    project_dir: str = ".",
    *,
    compose_file: str = "",
    apply: bool = False,
    allow_unverified_dlux: bool = False,
    include_diff: bool = False,
    command_runner=subprocess.run,
) -> Dict[str, Any]:
    return _apply_stack_migration(
        project_dir,
        compose_file=compose_file,
        transform=_transform_to_hardened,
        redeploy_command=APPLY_COMMAND,
        apply=apply,
        allow_unverified_dlux=allow_unverified_dlux,
        include_diff=include_diff,
        command_runner=command_runner,
    )


def enable_post_start_label(
    project_dir: str = ".",
    *,
    compose_file: str = "",
    apply: bool = False,
    allow_unverified_dlux: bool = False,
    include_diff: bool = False,
    command_runner=subprocess.run,
) -> Dict[str, Any]:
    return _apply_stack_migration(
        project_dir,
        compose_file=compose_file,
        transform=_transform_post_start_to_label,
        redeploy_command=APPLY_COMMAND,
        apply=apply,
        allow_unverified_dlux=allow_unverified_dlux,
        include_diff=include_diff,
        command_runner=command_runner,
    )


def migrate_dlux_updater(
    project_dir: str = ".",
    *,
    compose_file: str = "",
    apply: bool = False,
    allow_unverified_dlux: bool = False,
    include_diff: bool = False,
    command_runner=subprocess.run,
) -> Dict[str, Any]:
    """Migrate local tools runtime references to the packaged DjangoLux runtime.

    Pure, deployment-safe file transform (idempotent) plus the shared
    validate/backup/write. It is the CALLER's job to confirm the project image
    actually ships the packaged runtime before applying — the compose on a pulled
    deployment has no requirements.txt to read, so the image itself (via ``dlux
    --version``) is the only authoritative signal.
    """
    return _apply_stack_migration(
        project_dir,
        compose_file=compose_file,
        transform=_migrate_dlux_updater_command,
        redeploy_command=APPLY_COMMAND,
        apply=apply,
        allow_unverified_dlux=allow_unverified_dlux,
        include_diff=include_diff,
        command_runner=command_runner,
    )


def normalize_restart_labels(
    project_dir: str = ".",
    *,
    compose_file: str = "",
    apply: bool = False,
    allow_unverified_dlux: bool = False,
    include_diff: bool = False,
    command_runner=subprocess.run,
) -> Dict[str, Any]:
    """Install missing org.dlux.restart labels on generated stack services."""
    return _apply_stack_migration(
        project_dir,
        compose_file=compose_file,
        transform=_ensure_restart_labels,
        redeploy_command=APPLY_COMMAND,
        apply=apply,
        allow_unverified_dlux=allow_unverified_dlux,
        include_diff=include_diff,
        command_runner=command_runner,
    )


def run_enable_agent(args) -> int:
    try:
        result = enable_agent(
            args.project_dir,
            compose_file=args.file or "",
            apply=args.apply,
            allow_unverified_dlux=args.allow_unverified_dlux,
            include_diff=not args.json and not args.apply,
        )
    except (AgentInstallError, OSError) as exc:
        if args.json:
            print(json.dumps({"error": str(exc)}, sort_keys=True))
        else:
            print(f"✖ agent enable: {exc}", file=sys.stderr)
        return 2
    if args.json:
        print(json.dumps(result, sort_keys=True))
        return 0
    mode = "Applied" if result["applied"] else "Dry run"
    files = ", ".join(result["files"]) if result["files"] else "no changes"
    print(f"{mode}: {files}")
    for warning in result["warnings"]:
        print(f"⚠ {warning}")
    if result.get("diff"):
        print(result["diff"], end="" if result["diff"].endswith("\n") else "\n")
    if result["backup_root"]:
        print(f"Preserved originals: {result['backup_root']}")
    if result["command"]:
        print(f"Redeploy once: {result['command']}")
    else:
        print("Agent topology is already enabled.")
    return 0


def run_enable_executor(args) -> int:
    try:
        result = enable_executor(
            args.project_dir,
            compose_file=args.file or "",
            apply=args.apply,
            allow_unverified_dlux=args.allow_unverified_dlux,
            include_diff=not args.json and not args.apply,
        )
    except (AgentInstallError, OSError) as exc:
        if args.json:
            print(json.dumps({"error": str(exc)}, sort_keys=True))
        else:
            print(f"✖ executor enable: {exc}", file=sys.stderr)
        return 2
    if args.json:
        print(json.dumps(result, sort_keys=True))
        return 0
    mode = "Applied" if result["applied"] else "Dry run"
    files = ", ".join(result["files"]) if result["files"] else "no changes"
    print(f"{mode}: {files}")
    for warning in result["warnings"]:
        print(f"⚠ {warning}")
    if result.get("diff"):
        print(result["diff"], end="" if result["diff"].endswith("\n") else "\n")
    if result["backup_root"]:
        print(f"Preserved originals: {result['backup_root']}")
    if result["command"]:
        print(f"Redeploy once: {result['command']}")
    else:
        print("Hardened executor topology is already enabled.")
    return 0
