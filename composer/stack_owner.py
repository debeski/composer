"""Stack files left owned by root, and giving them back to the project folder's owner.

Composer runs as root in its container. Up to 1.11.1 a rewrite by rename left
the file owned by root, so a deploy user that owns the project folder could no
longer overwrite its own ``compose.yml`` (or move an archive Composer made).
Every write now keeps the owner (``safe_files``); this repairs what is already
root's. It is separate from writing: ``check`` reports, ``check --fix`` gives
each file back to the project folder's owner even when its content needs no
change.

The rules: only when the project folder is not root's; only an entry owned by
uid 0 (another user's file is left alone); never through a link (``lchown``,
and a link itself is skipped); a regular file with more than one hard link is
reported and left alone, as ``app_permissions`` does; only when Composer runs
as root with CAP_CHOWN (``./start.sh``'s deployer, not ``composer-executor``),
since nobody else may give a file away.
"""

from __future__ import annotations

import os
import stat
from dataclasses import dataclass
from pathlib import Path
from typing import Iterable, List, Optional, Sequence, Tuple

#: Stack files by name, relative to the project folder.
STACK_FILES = (
    "compose.yml", "compose.yaml", "docker-compose.yml", "docker-compose.yaml",
    "compose.dev.yml", "compose.dev.yaml", "docker-compose.dev.yml",
    ".composer-image", ".composer-channel", "start.sh", "start.ps1",
    ".env", "secrets/.env", ".secrets/.env",
    ".proxy/Caddyfile", ".proxy/default.conf.template",
    ".nginx/default.conf.template", ".nginx/nginx.conf",
)
#: Folders that hold stack files; the folder itself is checked, not its other contents.
STACK_FOLDERS = (".proxy", ".nginx", "secrets", ".secrets", ".xclude")
#: Folders Composer fills itself (records, archives, a kept maintenance page): checked whole.
COMPOSER_TREES = (
    ".xclude/composer-check", ".xclude/dlux-agent-bootstrap", ".xclude/composer-deploy", ".proxy/maintenance",
)


@dataclass(frozen=True)
class Entry:
    path: Path
    relative: str
    links: int
    is_dir: bool


def project_owner(root) -> Optional[Tuple[int, int]]:
    try:
        info = os.stat(root)
    except OSError:
        return None
    return info.st_uid, info.st_gid


def _entry(root: Path, path: Path) -> Optional[Entry]:
    # No link anywhere between the project folder and the entry: ``lchown``
    # protects only the last name, and a linked parent would lead elsewhere.
    if Path(os.path.realpath(path.parent)) != path.parent or not path.parent.is_relative_to(root):
        return None
    try:
        info = os.lstat(path)
    except OSError:
        return None
    if info.st_uid != 0 or stat.S_ISLNK(info.st_mode):
        return None
    if not (stat.S_ISREG(info.st_mode) or stat.S_ISDIR(info.st_mode)):
        return None
    return Entry(path, str(path.relative_to(root)), info.st_nlink, stat.S_ISDIR(info.st_mode))


def _tree(root: Path, top: Path) -> Iterable[Path]:
    if not top.is_dir() or top.is_symlink():
        return
    yield top
    for folder, dirs, files in os.walk(top, followlinks=False):
        for name in sorted(dirs) + sorted(files):
            yield Path(folder) / name


def root_owned(root, extra: Sequence[str] = ()) -> List[Entry]:
    """The stack files under ``root`` owned by uid 0 while ``root`` itself is not; empty otherwise.

    ``extra`` adds files by name (the active Compose files, say).
    """
    base = Path(root).resolve()
    owner = project_owner(base)
    if owner is None or owner[0] == 0:
        return []
    seen, found = set(), []
    candidates: List[Path] = [base / name for name in (*STACK_FILES, *extra, *STACK_FOLDERS)]
    for tree in COMPOSER_TREES:
        candidates.extend(_tree(base, base / tree))
    for path in candidates:
        key = os.path.normpath(str(path))
        if key in seen or not os.path.normpath(str(path)).startswith(str(base)):
            continue
        seen.add(key)
        entry = _entry(base, Path(key))
        if entry is not None:
            found.append(entry)
    return found


def hard_linked(entries: Iterable[Entry]) -> List[Entry]:
    return [entry for entry in entries if not entry.is_dir and entry.links > 1]


def can_heal() -> bool:
    """Root with CAP_CHOWN: ``composer-executor`` (``cap_drop: ALL``) cannot give files away."""
    from .safe_files import can_chown

    return can_chown()


def heal(root, entries: Iterable[Entry]) -> Tuple[List[str], List[str]]:
    """Give each entry to the project folder's owner; return (given back, skipped with why).

    Each entry is looked at again right before it changes, without following a
    link, so one swapped for a link or for another user's file meanwhile is left alone.
    """
    base = Path(root).resolve()
    owner = project_owner(base)
    healed: List[str] = []
    skipped: List[str] = []
    if owner is None or owner[0] == 0 or not can_heal():
        return healed, skipped
    for entry in entries:
        current = _entry(base, entry.path)
        if current is None:
            continue
        if not current.is_dir and current.links > 1:
            skipped.append(f"{current.relative} (it has {current.links} hard links)")
            continue
        try:
            os.chown(current.path, *owner, follow_symlinks=False)
        except OSError as exc:
            skipped.append(f"{current.relative} ({exc.strerror or exc})")
            continue
        healed.append(current.relative)
    return healed, skipped


def describe(entries: Sequence[Entry], limit: int = 6) -> str:
    """The entries by name, the top ones first and the rest counted."""
    names = sorted({entry.relative for entry in entries}, key=lambda name: (name.count("/"), name))
    shown = names[:limit]
    more = len(names) - len(shown)
    return ", ".join(shown) + (f" and {more} more" if more else "")
