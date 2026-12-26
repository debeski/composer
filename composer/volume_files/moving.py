"""A folder moved by open folders, with a copy when it goes to another filesystem."""

from __future__ import annotations

import errno
import os
import shutil
import stat
from pathlib import Path
from typing import Optional, Union

from .files import _READ, new_file
from .folders import open_folder

#: Deeper than any DjangoLux release.
MAX_DEPTH = 64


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
