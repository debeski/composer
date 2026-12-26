"""A folder of the volume, opened one name after the other and made when it is missing."""

from __future__ import annotations

import errno
import os
import stat
from contextlib import contextmanager, suppress
from pathlib import Path
from typing import Iterator, Optional, Sequence

from .refusals import log_refusal, PathLike, set_aside_in
from .roots import _on_a_volume, is_on_a_volume

#: Folders whose content the site needs: one that cannot be used is an error, never put aside for its access rights.
_KEPT = frozenset({"state", "releases", "failed"})
_FOLDER = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_CLOEXEC", 0)


def open_folder(path: PathLike, folder: Optional[int] = None) -> int:
    """A descriptor of the folder ``path`` (below ``folder``); ``OSError`` for a link or anything else."""
    return os.open(path, _FOLDER, dir_fd=folder)


@contextmanager
def opened_folder(path: PathLike, folder: Optional[int] = None) -> Iterator[int]:
    opened = open_folder(path, folder)
    try:
        yield opened
    finally:
        os.close(opened)


class _CannotMake(PermissionError):
    """A folder is missing, and the one it belongs in takes nothing new."""


def own_folder(name: str, folder: int, *, where: PathLike = "", spare: bool = True, write: bool = False) -> int:
    """A descriptor of ``name`` in ``folder``, made when it is missing.

    Anything else at that name is set aside, and with ``spare`` so is a folder this
    process may not read, or not ``write`` in when it has to: Composer makes what
    belongs there again. One it may use is left alone, whoever owns it.
    """
    problem: Optional[OSError] = None
    needed = os.R_OK | os.X_OK | (os.W_OK if write else 0)
    for _attempt in range(5):
        try:
            opened = open_folder(name, folder)
        except FileNotFoundError:
            try:
                os.mkdir(name, dir_fd=folder)
            except FileExistsError:
                pass
            except PermissionError as exc:
                raise _CannotMake(exc.errno, exc.strerror, str(where or name)) from exc
            continue
        except OSError as exc:
            problem, reason = exc, "it is not a folder"
            if exc.errno in (errno.EACCES, errno.EPERM):
                if not spare:
                    raise _no_access(where or name) from exc
                reason = "it is a folder that cannot be used"
        else:
            if not spare or os.access(".", needed, dir_fd=opened):
                return opened
            os.close(opened)
            problem, reason = _no_access(where or name), "it is a folder that cannot be used"
        if set_aside_in(folder, name) is None and _exists(folder, name):
            raise problem
        log_refusal(where or name, reason, True)
    raise problem or OSError(errno.EBUSY, "it changes all the time", str(where or name))


def _no_access(where: PathLike) -> PermissionError:
    return PermissionError(errno.EACCES, "Composer may not use this folder of the runtime volume; './start.sh check --fix' "
                           "on the server gives it access", str(where))


def _exists(folder: int, name: str) -> bool:
    try:
        os.stat(name, dir_fd=folder, follow_symlinks=False)
    except OSError:
        return False
    return True


def reach(path: PathLike, *, make: bool = True, write: bool = False) -> int:
    """A descriptor of the folder ``path``. On a volume every name on the way is opened in the one before it.

    With ``make``, missing folders are made and anything else in their place is set
    aside; without it, both are an ``OSError``. ``write`` says that something is
    going to be made in it.
    """
    place = _on_a_volume(path)
    if place is None:
        if make:
            Path(path).mkdir(parents=True, exist_ok=True)
        return _operators(path)
    root, names = place
    if make:
        os.makedirs(root, exist_ok=True)
    opened = os.open(root, _FOLDER & ~getattr(os, "O_NOFOLLOW", 0))
    try:
        if not make:
            for name in names:
                deeper = open_folder(name, opened)
                os.close(opened)
                opened = deeper
            return opened
        return _made(opened, names, Path(root), write)
    except BaseException:
        os.close(opened)
        raise


def _operators(path: PathLike) -> int:
    """A folder outside the volumes; to use a name in it, it need not be readable."""
    try:
        return os.open(path, _FOLDER & ~getattr(os, "O_NOFOLLOW", 0))
    except PermissionError:
        enter = getattr(os, "O_PATH", getattr(os, "O_SEARCH", None))
        if enter is None:
            raise
        return os.open(path, enter | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_CLOEXEC", 0))


def _made(folder: int, names: Sequence[str], above: Path, write: bool, depth: int = 0) -> int:
    """``names`` below ``folder``, which is closed: each one own, made when it is missing."""
    if not names:
        return folder
    name, rest = names[0], names[1:]
    spare = depth > 0 or name not in _KEPT
    for again in (True, False):
        opened = own_folder(name, folder, where=above / name, spare=spare, write=write and not rest)
        try:
            deeper = _made(opened, rest, above / name, write, depth + 1)
        except _CannotMake as exc:
            os.close(opened)
            # Only the folder that has no room for its own next name, not the ones above it.
            if not again or not spare or exc.filename != str(above / name / rest[0]) or set_aside_in(folder, name) is None:
                raise
            log_refusal(above / name, "it is a folder that cannot be used", True)
            continue
        except BaseException:
            with suppress(OSError):
                os.close(opened)
            raise
        os.close(folder)
        return deeper
    raise AssertionError("unreachable")


@contextmanager
def reached(path: PathLike, *, make: bool = True, write: bool = False) -> Iterator[int]:
    opened = reach(path, make=make, write=write)
    try:
        yield opened
    finally:
        os.close(opened)


def volume_folder(path: PathLike) -> Path:
    """``path`` as a folder of its own, made when it is missing. Anything else at its name is set aside, never followed.

    A folder an operator chose may be a link to one: there only what is no folder at all is set aside.
    """
    folder = Path(path)
    place = _on_a_volume(folder)
    if (place is None or not place[1]) and os.path.lexists(folder) and not folder.is_dir():
        refuse(folder, "it is not a folder")
    os.close(reach(folder))
    return folder


def folder_again(path: PathLike) -> None:
    """Set aside what stands at the name of the volume's folder ``path`` and leads to none, and make the folder.

    A folder, a link to one and a missing one stay as they are. Nobody needs it this
    moment, so what cannot be put right is logged and stops nothing.
    """
    folder = Path(path)
    if not is_on_a_volume(folder) or not os.path.lexists(folder) or os.path.isdir(folder):
        return
    try:
        volume_folder(folder)
    except OSError as exc:
        reason = f"Composer cannot make one there ({exc.strerror or exc})"
        if os.path.lexists(folder):
            reason = "it could not be renamed; when Composer may not write there, './start.sh check --fix' on the server gives it access"
        log_refusal(folder, f"it is not a folder, and {reason}", False)


def share(path: PathLike) -> None:
    """Give group 0 everything on the folder ``path`` when this process owns it."""
    try:
        with reached(path, make=False) as folder:
            info = os.fstat(folder)
            if info.st_uid == os.geteuid() and stat.S_IMODE(info.st_mode) & 0o070 != 0o070:
                os.fchmod(folder, stat.S_IMODE(info.st_mode) | 0o070)
    except OSError:
        pass


def set_aside(path: PathLike) -> Optional[Path]:
    path = Path(path)
    try:
        with reached(path.parent, make=False) as folder:
            kept = set_aside_in(folder, path.name)
    except OSError:
        return None
    return path.with_name(kept) if kept else None


def refuse(path: PathLike, reason: str, *, aside: bool = True) -> None:
    if aside:
        set_aside(path)
    log_refusal(path, reason, aside)
