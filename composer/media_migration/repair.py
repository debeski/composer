"""What the stored-files repair changes in a project, as a preview and for real: the proxy files and the schema 3 to 4 stamps."""

from __future__ import annotations

import subprocess
from pathlib import Path
from typing import Any, Dict, Mapping, Sequence

from ..safe_files import read_stack_text
from ..stack_cleanup import _project_file
from ..stack_schema import preview_diff, restamp_secrets, restamp_step, secrets_note, STAMPED_FILES
from .access_rules import classify, LEGACY, migrate_caddyfile, migrate_nginx, PRIVATE
from .generated_routes import LEGACY_SCHEMA, TARGET_SCHEMA
from .project_state import _proxy_files
from .proxy_update import apply_proxy_updates
from .serving_headers import _hardenable, harden, serving_gaps


def _plan(project_root: Path, compose_files: Sequence[str]):
    sources = [_project_file(project_root, value) for value in compose_files]
    updates: Dict[Path, str] = {}
    schema_rewrite = False
    for _relative, path, kind in _proxy_files(project_root):
        text = read_stack_text(path)
        state = classify(text, kind)
        if state == LEGACY:
            schema_rewrite = True
            text = migrate_caddyfile(text) if kind == "caddy" else migrate_nginx(text)
            updates[path.resolve()] = harden(text, kind)
        elif state == PRIVATE and serving_gaps(text, kind) and _hardenable(text, kind):
            updates[path.resolve()] = harden(text, kind)
    if schema_rewrite:
        for path in (*sources, *(project_root / relative for relative in STAMPED_FILES)):
            path = path.resolve()
            if not path.is_file():
                continue
            text = updates.get(path, read_stack_text(path))
            restamped = restamp_step(text, LEGACY_SCHEMA, TARGET_SCHEMA)
            if restamped is not None:
                updates[path] = restamped
        restamp_secrets(project_root, updates, LEGACY_SCHEMA, TARGET_SCHEMA)
    return sources, updates


def preview(project_dir: str, compose_files: Sequence[str]) -> Dict[str, Any]:
    """What ``migrate`` would change, as unified diffs. Writes nothing."""
    project_root = Path(project_dir).resolve()
    _sources, updates = _plan(project_root, compose_files)
    if not updates:
        return {"files": [], "diff": "", "note": ""}
    secrets = secrets_note(project_root, updates, TARGET_SCHEMA)
    return {
        "files": sorted(str(path.relative_to(project_root)) for path in updates),
        "diff": preview_diff(project_root, updates),
        "note": " ".join(
            ["The proxy config is validated first; the proxy is then recreated so it reads it."]
            + ([secrets] if secrets else [])
        ),
    }


def migrate(
    project_dir: str,
    compose_files: Sequence[str],
    *,
    environment: Mapping[str, str] | None = None,
    command_runner=subprocess.run,
    recreate: bool = True,
) -> Dict[str, Any]:
    project_root = Path(project_dir).resolve()
    sources, updates = _plan(project_root, compose_files)
    return apply_proxy_updates(
        project_root, sources, updates, archive_name="media-migration",
        environment=environment, command_runner=command_runner, recreate=recreate,
    )
