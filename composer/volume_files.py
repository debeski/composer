"""Folders of the runtime volume, used by an open folder instead of by a path.

Other services write the volume too, so a name on it can change its meaning between
two steps. What is made, moved or removed here goes by the descriptor of a folder that
was opened as a folder, and every new file is one nobody had made before.
"""

from __future__ import annotations

import errno
import os
import shutil
import stat
import uuid
from contextlib import contextmanager
from pathlib import Path
from typing import BinaryIO, Iterator, Optional, Sequence, Union

#: Deeper than any DjangoLux release.
MAX_DEPTH = 64
_FOLDER = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_CLOEXEC", 0)
_READ = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_CLOEXEC", 0)
_NEW = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_CLOEXEC", 0)


def open_folder(path: Union[str, Path], folder: Optional[int] = None) -> int:
    """A descriptor of the folder ``path`` (below ``folder``); ``OSError`` for a link or anything else."""
    return os.open(path, _FOLDER, dir_fd=folder)


@contextmanager
def opened_folder(path: Union[str, Path], folder: Optional[int] = None) -> Iterator[int]:
    opened = open_folder(path, folder)
    try:
        yield opened
    finally:
        os.close(opened)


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
