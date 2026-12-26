"""The archive folder of one repair, and the candidate copies a repair validates before it writes."""

import os
import stat
import tempfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Mapping

from .. import safe_files
from .service_blocks import StackCleanupError


def _archive_root(project_root: Path) -> Path:
    base = project_root / ".xclude" / "composer-check"
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    destination = base / stamp
    suffix = 1
    while destination.exists():
        suffix += 1
        destination = base / f"{stamp}-{suffix}"
    safe_files.make_stack_dirs(destination, project_root)
    return destination


def _project_file(project_root: Path, value: str) -> Path:
    path = Path(value)
    path = (path if path.is_absolute() else project_root / path).resolve()
    if not path.is_relative_to(project_root) or not path.is_file():
        raise StackCleanupError(
            f"The Compose file must exist inside the project directory: {value}"
        )
    return path


def _stage_candidate(source: Path, contents: str) -> Path:
    descriptor, temporary = tempfile.mkstemp(
        prefix=f".{source.name}.composer-check-",
        suffix=".tmp",
        dir=source.parent,
        text=True,
    )
    path = Path(temporary)
    try:
        # In the source's own line endings, as the source will be written.
        from ..stack_schema import line_ending

        with os.fdopen(
            descriptor, "w", encoding="utf-8", errors="surrogateescape", newline=line_ending(source)
        ) as stream:
            stream.write(contents)
            stream.flush()
            os.fsync(stream.fileno())
        path.chmod(stat.S_IMODE(source.stat().st_mode))
        safe_files.keep_owner(path, safe_files.owner_for(source))
    except Exception:
        # A half-written copy of our own, on a disk that is probably full.
        path.unlink(missing_ok=True)
        raise
    return path


def _archive_staged(
    project_root: Path,
    staged: Mapping[Path, Path],
    archive_root: Path,
    directory: str,
) -> None:
    for source, candidate in staged.items():
        if not candidate.exists():
            continue
        relative = source.relative_to(project_root)
        destination = archive_root / directory / relative
        safe_files.make_stack_dirs(destination.parent, project_root)
        candidate.replace(destination)
