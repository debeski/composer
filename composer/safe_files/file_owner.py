"""Who owns a file Composer creates or replaces in the project folder, and whether this process may give it away."""

from __future__ import annotations

import os
from pathlib import Path
from typing import Optional, Tuple, Union

PathLike = Union[str, os.PathLike]


def _owner_of(path: Path, *, follow: bool) -> Optional[Tuple[int, int]]:
    try:
        info = os.stat(path) if follow else os.lstat(path)
    except OSError:
        return None
    return info.st_uid, info.st_gid


def owner_for(path: PathLike, root: Optional[PathLike] = None) -> Optional[Tuple[int, int]]:
    """The owner of a host stack file Composer creates or replaces at ``path``.

    The file's own owner, or for a new file its folder's. Root is not an answer
    inside a project folder root does not own (``root``, by default the file's
    folder): Composer runs as root in its container, and that is the owner 1.11.0
    left on the files it rewrote. The project folder's owner is used instead.
    None when nothing can be read.
    """
    target = Path(path)
    owner = _owner_of(target, follow=False) if os.path.lexists(target) else None
    owner = owner or _owner_of(target.parent, follow=True)
    project = _owner_of(Path(root) if root is not None else target.parent, follow=True)
    if owner is not None and owner[0] == 0 and project is not None and project[0] != 0:
        return project
    return owner


#: CAP_CHOWN's bit in /proc/self/status CapEff.
_CAP_CHOWN = 1 << 0


def can_chown() -> bool:
    """Whether this process may give a file to another user: root with CAP_CHOWN.

    ``composer-executor`` runs as root under ``cap_drop: ALL`` with only
    ``DAC_OVERRIDE``: it may write any file but give none away.
    """
    if not (hasattr(os, "geteuid") and os.geteuid() == 0):
        return False
    try:
        with open("/proc/self/status", encoding="ascii") as stream:
            for line in stream:
                if line.startswith("CapEff:"):
                    return bool(int(line.split()[1], 16) & _CAP_CHOWN)
    except (OSError, ValueError, IndexError):
        pass
    return True


def keep_owner(file: Union[int, PathLike], owner: Optional[Tuple[int, int]]) -> None:
    """Give ``file`` (a descriptor, or a path that is not followed) to ``owner``.

    Only root may hand a file to another user; anyone else keeps the file as
    theirs, which is already the owner when they own the stack.
    """
    if owner is None:
        return
    try:
        if isinstance(file, int):
            os.fchown(file, *owner)
        else:
            os.chown(file, *owner, follow_symlinks=False)
    except (OSError, AttributeError, NotImplementedError):
        pass
