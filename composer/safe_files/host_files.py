"""Rewrites, archives and replaces the stack files in the project folder. An existing file is rewritten in place, so it stays the same file; only the wrappers and the secrets file are replaced by rename."""

from __future__ import annotations

import errno
import os
import shutil
import stat
import tempfile
from pathlib import Path
from typing import Iterable, Optional, Union

from .. import file_acl
from .file_owner import can_chown, keep_owner, owner_for, PathLike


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
            if not final_mode & 0o077:
                # The secrets file: whom `setfacl` let in keeps reading it. After the mode, which would shut the list.
                file_acl.carry_users(file_acl.read(target), stream.fileno())
        os.replace(temporary, target)
    except BaseException:
        if os.path.lexists(temporary):
            os.unlink(temporary)
        raise
    return target
