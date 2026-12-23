"""Writing and reading files on a volume other services can write to, and host stack files.

The runtime volume is group-writable by the app services, so a name Composer is
about to write can already exist as a symlink someone else planted. A fixed temp
name (``.x.json.tmp``) opened with ``open("w")`` follows that link and writes
Composer's bytes wherever it points. These helpers never open a name that is
predictable: the temp file is created exclusively under a random name, and
reads refuse symlinks and anything that is not a regular file of bounded size.
"""

from __future__ import annotations

import errno
import json
import os
import shutil
import stat
import tempfile
from pathlib import Path
from typing import Any, Iterable, Optional, Tuple, Union

from .app_permissions import SHARED_FILE_MODE

PathLike = Union[str, os.PathLike]

#: The default ceiling for a JSON document another service hands Composer.
MAX_DOCUMENT_BYTES = 65536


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


# --- Host stack files ---------------------------------------------------------
#
# One rule for every file of a deployment that lives in the project folder
# (Compose files, proxy configs, .composer-image, .composer-channel, Composer's
# records and archives under .xclude/): an existing file is rewritten in place,
# so it stays the same file, with its inode, owner, group, mode, ACLs and hard
# links. Two files are replaced by rename instead, because overwriting them in
# place is wrong: the wrappers (a running shell reads its script by offset) and
# the secrets file (a crash must leave the old file or the new one, never half
# of either). A file Composer creates, and a replacement, takes ``owner_for``.

def line_ending_of(data: bytes) -> str:
    """``"\r\n"`` for CRLF text, ``"\r"`` for CR alone, else ``"\n"``; a mix goes by its majority."""
    crlf = data.count(b"\r\n")
    lf = data.count(b"\n")
    if not lf and data.count(b"\r"):
        return "\r"
    return "\r\n" if crlf and crlf * 2 >= lf else "\n"


def _encode(data: Union[str, bytes], newline: str) -> bytes:
    if isinstance(data, bytes):
        return data
    if newline not in ("", "\n"):
        data = data.replace("\n", newline)
    return data.encode("utf-8", "surrogateescape")


def _write_all(descriptor: int, payload: bytes) -> None:
    os.lseek(descriptor, 0, os.SEEK_SET)
    view = memoryview(payload)
    while view:
        view = view[os.write(descriptor, view):]
    os.ftruncate(descriptor, len(payload))
    os.fsync(descriptor)


def _read_all(descriptor: int) -> bytes:
    chunks = []
    while True:
        chunk = os.read(descriptor, 1 << 16)
        if not chunk:
            return b"".join(chunks)
        chunks.append(chunk)


class NotUtf8Error(OSError):
    """A stack file with a byte that is not UTF-8: Composer reads it and never rewrites it."""


def read_stack_text(path: PathLike) -> str:
    """A stack file's text, its line ends as ``\\n``. A byte that is not UTF-8 is kept as it is, never an error.

    Caddy accepts such a byte in a comment. ``ensure_utf8`` stops a rewrite of the file.
    """
    text = Path(path).read_bytes().decode("utf-8", "surrogateescape")
    return text.replace("\r\n", "\n").replace("\r", "\n")


def not_utf8_line(path: PathLike) -> int:
    """The first line, from 1, with a byte that is not UTF-8; 0 when there is none."""
    data = Path(path).read_bytes()
    try:
        data.decode("utf-8")
    except UnicodeDecodeError as exc:
        return data.count(b"\n", 0, exc.start) + 1
    return 0


def ensure_utf8(paths: Iterable[PathLike]) -> None:
    for path in paths:
        line = not_utf8_line(path) if Path(path).is_file() else 0
        if line:
            raise NotUtf8Error(
                f"{Path(path).name} line {line} has a letter that is not UTF-8, so Composer does not change the file. "
                "Save it as UTF-8, then run './start.sh check --fix' again."
            )


def _refuse_link(path: Path, exc: OSError) -> OSError:
    if exc.errno == errno.ELOOP:
        return OSError(errno.ELOOP, f"{path} is a symbolic link; Composer does not write through links", str(path))
    return exc


def rewrite_stack_file(path: PathLike, data: Union[str, bytes], *, root: Optional[PathLike] = None,
                       newline: Optional[str] = None, mode: int = 0o644) -> Path:
    """Write ``data`` into the host stack file at ``path`` in place; return the path.

    The file is opened without following a link, and must be a regular file.
    Text (LF) is written in the file's own line endings unless ``newline`` says
    otherwise (``""`` writes it as given); bytes are written as given. If the
    write fails part way, the old bytes are put back and the error is raised.
    A missing file is created exclusively, ``mode``, owned by ``owner_for``.
    The caller archives the old copy first (``archive_stack_file``).
    """
    target = Path(path)
    flags = os.O_RDWR | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_CLOEXEC", 0)
    try:
        descriptor = os.open(target, flags)
    except FileNotFoundError:
        return _create_stack_file(target, _encode(data, newline or "\n"), root=root, mode=mode, data=data,
                                  newline=newline)
    except OSError as exc:
        raise _refuse_link(target, exc) from None
    try:
        if not stat.S_ISREG(os.fstat(descriptor).st_mode):
            raise OSError(errno.EINVAL, f"{target} is not a regular file", str(target))
        old = _read_all(descriptor)
        payload = _encode(data, line_ending_of(old) if newline is None else newline)
        if payload == old:
            return target
        try:
            _write_all(descriptor, payload)
        except BaseException:
            try:
                _write_all(descriptor, old)
            except OSError:
                pass
            raise
    finally:
        os.close(descriptor)
    return target


def _create_stack_file(target: Path, payload: bytes, *, root, mode: int, data, newline) -> Path:
    owner = owner_for(target, root)  # before it exists: its folder's
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_CLOEXEC", 0)
    try:
        descriptor = os.open(target, flags, 0o600)
    except FileExistsError:
        # Someone created it since: it is the existing file now.
        return rewrite_stack_file(target, data, root=root, newline=newline, mode=mode)
    try:
        os.fchmod(descriptor, mode)
        keep_owner(descriptor, owner)
        _write_all(descriptor, payload)
    except BaseException:
        # Created by this call and not complete: an empty or half file would
        # read as a damaged one (an unreadable .composer-image), so it goes.
        os.close(descriptor)
        os.unlink(target)
        raise
    os.close(descriptor)
    return target


def make_stack_dirs(path: PathLike, root: Optional[PathLike] = None) -> Path:
    """``path`` and its missing parents as folders, each owned by ``owner_for`` (like ``mkdir -p``)."""
    target = Path(path)
    missing = []
    walk = target
    while not os.path.lexists(walk):
        missing.append(walk)
        if walk.parent == walk:
            break
        walk = walk.parent
    for folder in reversed(missing):
        owner = owner_for(folder, root)  # before it exists: its parent's
        try:
            os.mkdir(folder)
        except FileExistsError:
            continue
        keep_owner(folder, owner)
    if not target.is_dir():
        raise NotADirectoryError(errno.ENOTDIR, f"{target} is not a folder", str(target))
    return target


def archive_stack_file(source: PathLike, destination: PathLike, *, root: Optional[PathLike] = None) -> Path:
    """Copy ``source`` to ``destination`` (under ``.xclude/``) with its mode and times, owned by ``owner_for``.

    A link is copied as a link, never followed.
    """
    source, destination = Path(source), Path(destination)
    make_stack_dirs(destination.parent, root)
    shutil.copy2(source, destination, follow_symlinks=False)
    keep_owner(destination, owner_for(destination.parent, root))
    return destination


def replace_keeps_owner(path: PathLike, root: Optional[PathLike] = None) -> bool:
    """Whether ``replace_stack_file`` can give the new file ``path``'s owner from this process."""
    owner = owner_for(path, root)
    if owner is None or can_chown() or not os.path.lexists(path):
        return True
    # Anyone may give their own file to a group they belong to.
    return hasattr(os, "geteuid") and owner[0] == os.geteuid() and owner[1] in {os.getegid(), *os.getgroups()}


def replace_stack_file(path: PathLike, data: Union[str, bytes], *, root: Optional[PathLike] = None,
                       mode: Optional[int] = None) -> Path:
    """Replace ``path`` by a new file renamed over it: for the wrappers and the secrets file only.

    The new file is created 0600 under a random name beside it (never readable
    by anyone else, even for a moment), written and synced, then given the old
    file's mode (or ``mode``) and ``owner_for``'s owner, and renamed over the
    old one. A crash leaves the old file or the new one, never half of either;
    a failure leaves no temp file behind (it may hold secrets).
    """
    target = Path(path)
    try:
        before = os.lstat(target)
    except FileNotFoundError:
        before = None
    if before is not None and stat.S_ISLNK(before.st_mode):
        raise OSError(errno.ELOOP, f"{target} is a symbolic link; Composer does not write through links", str(target))
    final_mode = mode if mode is not None else (stat.S_IMODE(before.st_mode) if before is not None else 0o600)
    owner = owner_for(target, root)
    descriptor, temporary = tempfile.mkstemp(dir=str(target.parent), prefix=f".{target.name}.composer-", suffix=".tmp")
    try:
        with os.fdopen(descriptor, "wb") as stream:
            os.fchmod(stream.fileno(), 0o600)
            keep_owner(stream.fileno(), owner)
            given = os.fstat(stream.fileno())
            if before is not None and owner is not None and (given.st_uid, given.st_gid) != owner:
                # A rename would hand the file to this process (root without
                # CAP_CHOWN, in composer-executor): refuse rather than take it away.
                raise PermissionError(
                    errno.EPERM,
                    f"Composer cannot keep {target.name}'s owner ({owner[0]}:{owner[1]}) here: this process may "
                    "not change owners (composer-executor may not). Nothing was changed; run the same command "
                    "through ./start.sh from the project folder.",
                    str(target),
                )
            stream.write(_encode(data, "\n"))
            stream.flush()
            os.fsync(stream.fileno())
            os.fchmod(stream.fileno(), final_mode)
        os.replace(temporary, target)
    except BaseException:
        if os.path.lexists(temporary):
            os.unlink(temporary)
        raise
    return target


def atomic_write_bytes(path: PathLike, data: bytes, *, mode: int = SHARED_FILE_MODE) -> Path:
    """Write ``data`` to a fresh random temp file beside ``path``, then rename it over.

    The rename replaces whatever ``path`` was, a planted symlink included,
    without following it. For the runtime volume; host stack files go through
    ``rewrite_stack_file``.
    """
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    descriptor, temporary = tempfile.mkstemp(
        dir=str(target.parent), prefix=f".{target.name}.", suffix=".tmp"
    )
    try:
        os.fchmod(descriptor, mode)
        with os.fdopen(descriptor, "wb") as stream:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, target)
    except BaseException:
        try:
            os.unlink(temporary)
        except OSError:
            pass
        raise
    return target


def atomic_write_text(path: PathLike, text: str, *, mode: int = SHARED_FILE_MODE) -> Path:
    return atomic_write_bytes(path, text.encode("utf-8"), mode=mode)


def atomic_write_json(path: PathLike, payload: Any, *, sort_keys: bool = True,
                      mode: int = SHARED_FILE_MODE) -> Path:
    return atomic_write_text(path, json.dumps(payload, sort_keys=sort_keys) + "\n", mode=mode)


def read_bounded(path: PathLike, limit: int = MAX_DOCUMENT_BYTES) -> bytes:
    """A regular file's bytes, refusing a symlink, a FIFO or more than ``limit`` bytes.

    Raises ``OSError`` for every refusal, so callers that already treat an
    unreadable file as absent need no new branch.
    """
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    flags |= getattr(os, "O_CLOEXEC", 0)
    descriptor = os.open(path, flags)
    with os.fdopen(descriptor, "rb") as stream:
        info = os.fstat(stream.fileno())
        if not stat.S_ISREG(info.st_mode):
            raise OSError(f"{path} is not a regular file")
        if info.st_size > limit:
            raise OSError(f"{path} is larger than {limit} bytes")
        data = stream.read(limit + 1)
    if len(data) > limit:
        raise OSError(f"{path} is larger than {limit} bytes")
    return data


def read_tail(path: PathLike, limit: int) -> bytes:
    """The last ``limit`` bytes of a regular file, refusing a symlink."""
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    flags |= getattr(os, "O_CLOEXEC", 0)
    descriptor = os.open(path, flags)
    with os.fdopen(descriptor, "rb") as stream:
        info = os.fstat(stream.fileno())
        if not stat.S_ISREG(info.st_mode):
            raise OSError(f"{path} is not a regular file")
        if info.st_size > limit:
            stream.seek(info.st_size - limit)
        return stream.read(limit)
