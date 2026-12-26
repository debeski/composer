"""Files written, read and removed by the open folder they are in."""

from __future__ import annotations

import os
import shutil
import uuid
from pathlib import Path
from typing import BinaryIO, Sequence

from .folders import open_folder, reached
from .refusals import PathLike

_READ = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_CLOEXEC", 0)
_NEW = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_CLOEXEC", 0)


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
