"""Folders and files of the runtime volume, used by an open folder instead of by a path.

Other services write the volume too, so a name on it can change its meaning between
two steps. Every path below the volume's root is opened one name after the other, never
through a link; what is made, read, moved or removed there goes by the descriptor of the
folder that was opened, and every new file is one nobody had made before. The root itself
is a mount point, the one name nobody else can change.

A path outside the volumes this process knows (``volume_root``) is an operator's own and
is used as it is written.
"""

from __future__ import annotations

import errno
import os
import shutil
import stat
import time
import uuid
from collections import OrderedDict
from contextlib import contextmanager, suppress
from pathlib import Path
from typing import BinaryIO, Dict, Iterator, Optional, Sequence, Tuple, Union

PathLike = Union[str, os.PathLike]

#: Where the generated stacks mount the volume; ``volume_root`` adds the others.
DEFAULT_ROOT = "/opt/dlux-runtime"
_ROOTS = {DEFAULT_ROOT}
#: An operator's own links to a state folder: such a path is followed once, at its start.
_LINKED: set = set()
#: State folders ``volume_of`` has judged: a link put there later changes nothing for this process.
_DECIDED: set = set()
#: The names a volume's folders have: at its root, in ``state/`` and in the agent's folder.
_FOLDERS = frozenset({"state", "releases", "staging", "downloads", "failed", "proxy", "agent", "relay", "requests", "results"})
#: How a child process learns of a state folder that is not at the default root (``for_children``).
STATE_VARIABLE = "COMPOSER_RUNTIME_STATE"
_OPERATORS_LINK = "link:"
#: Deeper than any DjangoLux release.
MAX_DEPTH = 64
#: A refused entry is renamed to ``<name>.refused`` beside it.
REFUSED_SUFFIX = ".refused"
#: The same refusal is logged again only after this many seconds.
LOG_REPEAT_SECONDS = 300.0
#: Folders whose content the site needs: one that cannot be used is an error, never put aside for its access rights.
_KEPT = frozenset({"state", "releases", "failed"})

_FOLDER = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_CLOEXEC", 0)
_READ = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_CLOEXEC", 0)
_NEW = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_CLOEXEC", 0)
_logged: "OrderedDict[Tuple[str, str], float]" = OrderedDict()
_LOGGED_MAX = 256


# --- What is refused -----------------------------------------------------------


def log_refusal(path: PathLike, reason: str, aside: bool) -> None:
    key = (str(path), reason)
    now = time.monotonic()
    last = _logged.get(key)
    if last is not None and now - last < LOG_REPEAT_SECONDS:
        return
    _logged[key] = now
    _logged.move_to_end(key)
    while len(_logged) > _LOGGED_MAX:
        _logged.popitem(last=False)
    try:
        print(f"⚠ refused {path}: {reason}; {'set aside, ' if aside else ''}not read", flush=True)
    except (OSError, ValueError, RuntimeError):
        # The hangup handler opens the log too: the terminal is gone, perhaps in the middle of a line.
        pass


def set_aside_in(folder: int, name: str) -> Optional[str]:
    """Rename ``name`` in ``folder`` out of the way without opening or following it.

    ``<name>.refused`` is reused, so repeated plants do not pile up; a planted
    directory under that name falls back to a unique one. None when the rename
    is not possible (the entry is still never read).
    """
    for target in (f"{name}{REFUSED_SUFFIX}", f"{name}{REFUSED_SUFFIX}-{time.time_ns()}"):
        try:
            os.rename(name, target, src_dir_fd=folder, dst_dir_fd=folder)
            return target
        except FileNotFoundError:
            return None
        except OSError:
            continue
    return None


# --- Folders -------------------------------------------------------------------


def volume_root(path: PathLike) -> None:
    """``path`` is the root of a runtime volume: nothing is followed in the folders such a volume has."""
    _ROOTS.update({os.path.abspath(path), os.path.realpath(path)})


def volume_of(state: PathLike) -> None:
    """``state`` holds the requests: ``<root>/state`` in the generated stacks, else a folder an operator chose.

    A link that stands there already, on another path than the generated one, is that operator's own.
    """
    folder = Path(os.path.abspath(state))
    if str(folder) in _DECIDED:
        return
    _DECIDED.add(str(folder))
    if folder.name != "state" or folder.parent == folder.parent.parent:
        volume_root(folder)
    elif folder.is_symlink() and folder.is_dir() and str(folder.parent) != DEFAULT_ROOT:
        _LINKED.add(str(folder))
    else:
        volume_root(folder.parent)


def for_children(state: PathLike) -> Dict[str, str]:
    """The variable that tells a child process what ``volume_of`` decided here: a link may stand there by now."""
    folder = os.path.abspath(state)
    return {STATE_VARIABLE: f"{_OPERATORS_LINK if folder in _LINKED else ''}{folder}"}


def _told_by_parent(value: str) -> None:
    _DECIDED.add(value.removeprefix(_OPERATORS_LINK))
    if value.startswith(_OPERATORS_LINK):
        _LINKED.add(value[len(_OPERATORS_LINK):])
    elif value:
        folder = Path(value)
        volume_root(folder.parent if folder.name == "state" and folder.parent != folder.parent.parent else folder)


def _on_a_volume(path: PathLike) -> Optional[Tuple[str, Tuple[str, ...]]]:
    """``(root, names below it)`` of a path on a known volume, else None."""
    full = os.path.abspath(path)
    # The outermost root first: what lies below another one can be swapped itself.
    for root in (*_LINKED, *sorted(_ROOTS, key=len)):
        if full != root and not full.startswith(root.rstrip("/") + "/"):
            continue
        names = tuple(name for name in os.path.relpath(full, root).split("/") if name != ".")
        # Beside the volume's own folders an operator may keep others, linked or not.
        if root == DEFAULT_ROOT or not names or names[0] in _FOLDERS:
            return root, names
    return None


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


def is_on_a_volume(file: PathLike) -> bool:
    """Whether ``file`` lies in one of the volume's folders."""
    return _on_a_volume(Path(file).parent) is not None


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


# --- Files ---------------------------------------------------------------------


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


def replace_file(folder: int, name: str, data: bytes, *, mode: int) -> None:
    """Write ``name`` in ``folder`` whole: a new file renamed over it. A folder that has the name is renamed first."""
    temporary = f".{name}.{uuid.uuid4().hex}.tmp"
    here = {"src_dir_fd": folder, "dst_dir_fd": folder}
    try:
        with new_file(folder, [temporary]) as stream:
            os.fchmod(stream.fileno(), mode)
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        try:
            os.rename(temporary, name, **here)
        except IsADirectoryError:
            os.rename(name, f"{name}.refused-{uuid.uuid4().hex}", **here)
            os.rename(temporary, name, **here)
    except BaseException:
        try:
            os.unlink(temporary, dir_fd=folder)
        except OSError:
            pass
        raise


def write_file(path: PathLike, data: bytes, *, mode: int) -> Path:
    """``replace_file`` for a path; its folder is made when it is missing."""
    path = Path(path)
    with reached(path.parent, write=True) as folder:
        replace_file(folder, path.name, data, mode=mode)
    return path


def open_file(path: PathLike, flags: int = _READ, mode: int = 0o777) -> int:
    """``os.open`` below an opened folder. The default flags read, never wait and never follow a link."""
    path = Path(path)
    with reached(path.parent, make=False) as folder:
        return os.open(path.name, flags, mode, dir_fd=folder)


def clear(folder: int, *prefixes: str) -> None:
    """Remove the folders whose names start with one of ``prefixes``; rmtree itself refuses a link."""
    for name in os.listdir(folder):
        if name.startswith(prefixes):
            shutil.rmtree(name, ignore_errors=True, dir_fd=folder)


def make_folders(folder: int, names: Sequence[str]) -> int:
    """A descriptor of ``names`` below ``folder``, each made when it is missing."""
    opened = os.dup(folder)
    try:
        for name in names:
            try:
                os.mkdir(name, dir_fd=opened)
            except FileExistsError:
                pass
            deeper = open_folder(name, opened)
            os.close(opened)
            opened = deeper
    except BaseException:
        os.close(opened)
        raise
    return opened


def new_file(folder: int, names: Sequence[str]) -> BinaryIO:
    """A new file ``names`` below ``folder``, open for writing; one that is there already is an error."""
    parent = make_folders(folder, names[:-1])
    try:
        return os.fdopen(os.open(names[-1], _NEW, 0o666, dir_fd=parent), "wb")
    finally:
        os.close(parent)


# --- Moving a folder -----------------------------------------------------------


def _keep(descriptor: int, info: os.stat_result) -> None:
    os.fchmod(descriptor, stat.S_IMODE(info.st_mode))
    os.utime(descriptor, ns=(info.st_atime_ns, info.st_mtime_ns))


def _copy(source: int, target: int, depth: int = 0) -> None:
    if depth > MAX_DEPTH:
        raise OSError(errno.ENAMETOOLONG, "The release has folders deeper than any DjangoLux release")
    for name in os.listdir(source):
        info = os.stat(name, dir_fd=source, follow_symlinks=False)
        if stat.S_ISDIR(info.st_mode):
            inside = open_folder(name, source)
            try:
                os.mkdir(name, dir_fd=target)
                made = open_folder(name, target)
                try:
                    _copy(inside, made, depth + 1)
                    _keep(made, info)
                finally:
                    os.close(made)
            finally:
                os.close(inside)
        elif stat.S_ISREG(info.st_mode):  # A release holds nothing else.
            with os.fdopen(os.open(name, _READ, dir_fd=source), "rb") as reader, new_file(target, [name]) as writer:
                info = os.fstat(reader.fileno())
                if stat.S_ISREG(info.st_mode):
                    shutil.copyfileobj(reader, writer)
                    writer.flush()
                    _keep(writer.fileno(), info)


def move_folder(source: Union[str, Path], name: Union[str, Path], *, source_folder: Optional[int] = None,
                folder: Optional[int] = None) -> None:
    """Move the folder ``source`` to ``name``, by a copy when they are on different filesystems."""
    try:
        os.rename(source, name, src_dir_fd=source_folder, dst_dir_fd=folder)
        return
    except OSError as exc:
        if exc.errno != errno.EXDEV:
            raise
    reading = open_folder(source, source_folder)
    try:
        os.mkdir(name, dir_fd=folder)
        writing = open_folder(name, folder)
        try:
            _copy(reading, writing)
            _keep(writing, os.fstat(reading))
        finally:
            os.close(writing)
    finally:
        os.close(reading)
    shutil.rmtree(source, dir_fd=source_folder)


_told_by_parent(os.environ.get(STATE_VARIABLE) or "")
