"""Which Compose files the switch to snapshots changes, as a preview and for real: validated, archived, then written. Recreates nothing."""

from __future__ import annotations

import shutil
import subprocess
from pathlib import Path
from typing import Any, Dict, List, Mapping, Sequence

from .. import compose_edit
from ..safe_files import read_stack_text
from ..stack_cleanup import _archive_root, _compose_model, _project_file, _stage_candidate, StackCleanupError
from ..stack_schema import ensure_writable, preview_diff, write_updates
from ..worker_migration import _span
from .compose_command import _has_aof, rewrite_block
from .redis_command import AOF, classify, command_tokens, keeps_nothing, rdb_tokens, RedisPersistenceError, SERVICE, without_keep_writing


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


def plan(project_root: Path, compose_files: Sequence[str], strict: bool = True):
    """``(sources, updates, notes)``: each Compose file whose redis command turns the append-only file on."""
    project_root = Path(project_root).resolve()
    sources = _sources(project_root, compose_files, strict)
    updates: Dict[Path, str] = {}
    notes: List[str] = []
    for path in sources:
        text = read_stack_text(path)
        span = _span(text, SERVICE)
        if span is None:
            continue
        block = text[span[0]:span[1]]
        try:
            rewritten = rewrite_block(block)
        except RedisPersistenceError as exc:
            notes.append(f"{path.relative_to(project_root)}: {exc}")
            continue
        if rewritten != block:
            updates[path] = text[:span[0]] + rewritten + text[span[1]:]
    return sources, updates, notes


WRITES_NOTE = (
    "Redis then keeps taking writes when a snapshot fails, on a full disk for example, instead of refusing every one "
    "(--stop-writes-on-bgsave-error no, its other flags kept). redis is recreated after the repairs."
)
NOTE = (
    "Redis then keeps RDB snapshots (--appendonly no --save 60 1, its other flags kept): a hard stop can no longer "
    "leave a half-written append-only file it refuses to start from. Up to about a minute of cache and sessions "
    "can be lost after a crash, so a few users may sign in again. redis is recreated after the repairs."
)


def _redis_command(model: Mapping[str, Any]) -> List[str]:
    services = model.get("services") if isinstance(model.get("services"), dict) else {}
    redis = services.get(SERVICE) if isinstance(services.get(SERVICE), dict) else {}
    return command_tokens(redis.get("command")) or []


def preview(project_dir: str, compose_files: Sequence[str]) -> Dict[str, Any]:
    """What ``migrate`` would change, as unified diffs. Writes nothing."""
    project_root = Path(project_dir).resolve()
    _sources_, updates, notes = plan(project_root, compose_files, strict=False)
    if not updates:
        return {"files": [], "diff": "", "note": " ".join(notes), "aof": False}
    aof = any(_has_aof(read_stack_text(path)) for path in updates)
    return {
        "files": sorted(str(path.relative_to(project_root)) for path in updates),
        "diff": preview_diff(project_root, updates),
        "note": " ".join([NOTE if aof else WRITES_NOTE] + notes),
        "aof": aof,
    }


def migrate(
    project_dir: str,
    compose_files: Sequence[str],
    *,
    environment: Mapping[str, str] | None = None,
    command_runner=None,
) -> Dict[str, Any]:
    """Rewrite the redis command: validated, the originals archived, then written. Recreates nothing."""
    command_runner = command_runner or subprocess.run
    project_root = Path(project_dir).resolve()
    sources, updates, notes = plan(project_root, compose_files)
    result: Dict[str, Any] = {
        "applied": False,
        "files": sorted(str(path.relative_to(project_root)) for path in updates),
        "backup_root": "",
        "notes": notes,
    }
    if not updates:
        return result
    ensure_writable(project_root, updates)
    if not shutil.which("docker"):
        raise RedisPersistenceError("Docker is required to validate the Compose configuration with the new redis command.")
    staged: Dict[Path, Path] = {}
    try:
        for path in sources:
            if path in updates:
                staged[path] = _stage_candidate(path, updates[path])
        model = _compose_model(
            command_runner, project_root, [staged.get(path, path) for path in sources],
            environment, "The Compose configuration with the new redis command",
        )
        before = _compose_model(command_runner, project_root, sources, environment, "The Compose configuration as it is")
        compose_edit.compare(before, model, lambda change: change[0][:3] == ("services", SERVICE, "command"))
    finally:
        for candidate in staged.values():
            if candidate.exists():
                candidate.unlink()
    old, new = _redis_command(before), _redis_command(model)
    if classify(new) == AOF:
        raise RedisPersistenceError(
            "Another Compose file still turns redis's append-only file on; change its command there by hand."
        )
    if classify(old) == AOF and keeps_nothing(new):
        raise RedisPersistenceError(
            "A variable leaves redis's --save empty, so without the append-only file it would keep nothing; "
            "write the snapshot rule there by hand, such as --save 60 1."
        )
    # Unchanged is fine: another Compose file sets the command that runs. So is KEEP_WRITING beside a --save that a
    # variable leaves empty.
    if without_keep_writing(new) not in (without_keep_writing(old), without_keep_writing(rdb_tokens(old))):
        raise RedisPersistenceError(
            "The new redis command would not keep its other flags as they are (a variable that holds several words, "
            "for example); change it by hand."
        )
    archive = _archive_root(project_root)
    result["backup_root"] = str(archive)
    write_updates(project_root, updates, archive / "redis-persistence")
    result["applied"] = True
    return result
