"""Brings compose.dev.yml in line with the init containers, validated on top of the base Compose file."""

import difflib
import re
import shutil
import subprocess
from typing import Any, Dict

from .. import safe_files
from ..safe_files import read_stack_text
from .compose_blocks import _service_block_span, AgentInstallError
from .guarded_apply import _selected_compose_path, _validate_migration, _write_compose
from .packaged_runtime import _migrate_dlux_updater_command


def _ensure_environment_value(block: str, key: str, value: str) -> str:
    line = f'      {key}: "{value}"\n'
    pattern = re.compile(rf"(?m)^      {re.escape(key)}:[ \t]*.*\n")
    if pattern.search(block):
        return pattern.sub(line, block, count=1)
    if "    environment:\n" in block:
        return block.replace("    environment:\n", "    environment:\n" + line, 1)
    header = re.match(r"(?m)^  ([A-Za-z0-9_-]+):[ \t]*\n", block)
    if not header:
        return block
    return block[:header.end()] + "    environment:\n" + line + block[header.end():]


def _transform_dev_init_override(contents: str, project_slug: str) -> str:
    """Normalize compose.dev.yml after dlux-updater moves to init containers."""
    updated = contents
    if "  dlux-updater:\n" in updated:
        from ..stack_cleanup import remove_obsolete_service_blocks

        updated, _removed = remove_obsolete_service_blocks(updated, {"dlux-updater"})
    updated = _migrate_dlux_updater_command(updated, project_slug)
    for service in ("web", "worker", "celery"):
        span = _service_block_span(updated, service)
        if span is None:
            continue
        block = updated[span[0]:span[1]]
        if service != "web":
            block = block.replace(
                "dlux_runtime:/opt/dlux-runtime:ro",
                "dlux_runtime:/opt/dlux-runtime:rw",
            )
        block = _ensure_environment_value(block, "DLUX_INLINE_UPDATES_ENABLED", "False")
        updated = updated[:span[0]] + block + updated[span[1]:]
    return updated


def _apply_dev_override_migration(
    project_dir: str,
    *,
    compose_file: str,
    base_file: str,
    apply: bool,
    include_diff: bool,
    command_runner,
) -> Dict[str, Any]:
    project_root, selected_file, compose_path = _selected_compose_path(project_dir, compose_file)
    base_path = (project_root / base_file).resolve()
    if not base_path.is_relative_to(project_root) or not base_path.is_file():
        raise AgentInstallError("The base Compose file must exist inside the project directory.")
    contents = read_stack_text(compose_path)
    name_match = re.search(r"(?m)^name:\s*([A-Za-z0-9_-]+)\s*$", contents)
    if not name_match:
        raise AgentInstallError("Could not determine the generated Compose project name.")
    updated = _transform_dev_init_override(contents, name_match.group(1))
    changed = [str(compose_path.relative_to(project_root))] if updated != contents else []
    result: Dict[str, Any] = {
        "applied": False,
        "files": changed,
        "command": "./start.sh -d" if changed else "",
        "backup_root": "",
        "warnings": [],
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
    safe_files.ensure_utf8([compose_path])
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
        raise AgentInstallError("Docker Compose v2 is required to apply the dev override migration.")
    _validate_migration(command_runner, project_root, contents, updated, base=base_path)
    if changed:
        result["backup_root"] = str(_write_compose(project_root, compose_path, updated))
    result["applied"] = True
    return result


def migrate_dlux_dev_override(
    project_dir: str = ".",
    *,
    compose_file: str = "compose.dev.yml",
    base_file: str = "compose.yml",
    apply: bool = False,
    include_diff: bool = False,
    command_runner=subprocess.run,
) -> Dict[str, Any]:
    """Normalize the development override for the init-container topology."""
    return _apply_dev_override_migration(
        project_dir,
        compose_file=compose_file,
        base_file=base_file,
        apply=apply,
        include_diff=include_diff,
        command_runner=command_runner,
    )
