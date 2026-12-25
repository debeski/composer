"""Reading the request documents app services hand Composer on the runtime volume.

``web`` and ``worker`` can write the runtime volume, so whatever sits at a request
name may be a FIFO (an ``open()`` that never returns), a symlink (somebody else's
file), a directory, or a sparse file of any size. Every trigger, request and
acknowledgement the agent and the executor read goes through ``read_bytes``: it
never blocks, never follows a link and never reads more than its cap. A refused
entry is renamed aside and logged, so it can neither stall the loop nor fill the
log, and the next request the app writes by rename is read as usual.
"""

from __future__ import annotations

import errno
import json
import os
import stat
import time
from collections import OrderedDict
from pathlib import Path
from typing import Any, Iterable, Optional, Tuple, Union

PathLike = Union[str, os.PathLike]

#: The ceiling for one request, trigger or acknowledgement.
MAX_REQUEST_BYTES = 65536
#: A refused entry is renamed to ``<name>.refused`` beside it.
REFUSED_SUFFIX = ".refused"
#: The same refusal is logged again only after this many seconds.
LOG_REPEAT_SECONDS = 300.0
#: ``RecentTokens`` keeps this much of one; DjangoLux writes a UUID.
MAX_TOKEN = 128

_OPEN_FLAGS = (
    os.O_RDONLY
    | getattr(os, "O_NOFOLLOW", 0)
    | getattr(os, "O_NONBLOCK", 0)
    | getattr(os, "O_CLOEXEC", 0)
)
_logged: "OrderedDict[Tuple[str, str], float]" = OrderedDict()
_LOGGED_MAX = 256


def _kind(info: os.stat_result) -> str:
    mode = info.st_mode
    if stat.S_ISLNK(mode):
        return "a symbolic link"
    if stat.S_ISFIFO(mode):
        return "a FIFO"
    if stat.S_ISDIR(mode):
        return "a directory"
    if stat.S_ISSOCK(mode):
        return "a socket"
    if stat.S_ISCHR(mode) or stat.S_ISBLK(mode):
        return "a device"
    return "not a regular file"


def _refusal(info: os.stat_result, limit: int) -> Optional[str]:
    if not stat.S_ISREG(info.st_mode):
        return f"it is {_kind(info)}"
    if info.st_size > limit:
        return f"it is larger than {limit} bytes"
    return None


def _log(path: Path, reason: str, aside: bool) -> None:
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


def set_aside(path: PathLike) -> Optional[Path]:
    """Rename ``path`` out of the way without opening or following it.

    ``<name>.refused`` is reused, so repeated plants do not pile up; a planted
    directory under that name falls back to a unique one. None when the rename
    is not possible (the entry is still never read).
    """
    source = Path(path)
    for name in (f"{source.name}{REFUSED_SUFFIX}", f"{source.name}{REFUSED_SUFFIX}-{time.time_ns()}"):
        target = source.with_name(name)
        try:
            os.replace(source, target)
            return target
        except FileNotFoundError:
            return None
        except OSError:
            continue
    return None


def refuse(path: PathLike, reason: str, *, aside: bool = True) -> None:
    path = Path(path)
    if aside:
        set_aside(path)
    _log(path, reason, aside)


def read_bytes(path: PathLike, limit: int = MAX_REQUEST_BYTES, *,
               aside: bool = True) -> Optional[Tuple[bytes, os.stat_result]]:
    """``(data, fstat)`` for a regular file of at most ``limit`` bytes, else None.

    Absent and unreadable entries are None. A symlink, FIFO, directory, device,
    socket or oversized file is refused: logged, renamed aside when ``aside``,
    and None. The open is non-blocking and never follows a link, so the check
    and the read are about the same file.
    """
    path = Path(path)
    try:
        info = os.lstat(path)
    except OSError:
        return None
    reason = _refusal(info, limit)
    if reason is None:
        try:
            descriptor = os.open(path, _OPEN_FLAGS)
        except FileNotFoundError:
            return None
        except OSError as exc:
            if exc.errno != errno.ELOOP:
                return None
            reason = "it is a symbolic link"
        else:
            with os.fdopen(descriptor, "rb") as stream:
                info = os.fstat(stream.fileno())
                reason = _refusal(info, limit)
                if reason is None:
                    data = stream.read(limit + 1)
                    if len(data) <= limit:
                        return data, info
                    reason = f"it is larger than {limit} bytes"
    refuse(path, reason, aside=aside)
    return None


def parse_json(data: bytes) -> Any:
    """The JSON value in ``data``, or None when it is not JSON."""
    try:
        return json.loads(data.decode("utf-8"))
    except (ValueError, UnicodeDecodeError, RecursionError):
        return None


def read_json(path: PathLike, limit: int = MAX_REQUEST_BYTES, *, aside: bool = True) -> Any:
    got = read_bytes(path, limit, aside=aside)
    return None if got is None else parse_json(got[0])


def read_object(path: PathLike, limit: int = MAX_REQUEST_BYTES, *, aside: bool = True) -> dict:
    """The JSON object at ``path``, or ``{}`` when absent, refused or not an object."""
    value = read_json(path, limit, aside=aside)
    return value if isinstance(value, dict) else {}


def document_token(document: dict) -> str:
    """The ``token`` of a request or ack, or "" when it has none that can be written as text and kept in an ack."""
    token = str(document.get("token") or "").strip()
    if len(token) > MAX_TOKEN:
        return ""
    try:
        token.encode("utf-8")
    except UnicodeEncodeError:
        return ""
    return token


def writable(text) -> str:
    """``text`` as it can be printed and written: half a character, which JSON can hold, becomes ``?``."""
    return str(text or "").encode("utf-8", "replace").decode("utf-8")


def is_device(path: PathLike) -> bool:
    """A name under ``/dev/`` or ``/proc/``, such as ``/dev/stdout``: an operator gave it, for no service can put it there."""
    name = os.path.normpath(os.fspath(path))
    return name.startswith(("/dev/", "/proc/")) and not name.startswith("/dev/shm/")


def _open_append(path: PathLike) -> Optional[int]:
    """A descriptor that appends to a regular file, or None. Never through a link and never blocking.

    A FIFO opened for writing with no reader would hang the caller; a symlink
    would send Composer's bytes elsewhere. Both are refused and set aside.
    """
    flags = (os.O_WRONLY | os.O_APPEND | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0)
             | getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_CLOEXEC", 0))
    try:
        descriptor = os.open(path, flags, 0o664)
    except OSError as exc:
        if exc.errno in (errno.ELOOP, errno.ENXIO):
            refuse(path, "it is not a regular file")
        return None
    if not stat.S_ISREG(os.fstat(descriptor).st_mode):
        os.close(descriptor)
        refuse(path, "it is not a regular file")
        return None
    return descriptor


def open_log(path: PathLike) -> Optional[int]:
    """A descriptor that appends to the console log, or None when it cannot be written.

    A link or a pipe is set aside and the log starts again under its name. A device
    is opened as it is. A folder is left alone, and no missing folder is made.
    """
    if is_device(path):
        try:
            return os.open(path, os.O_WRONLY | os.O_APPEND | getattr(os, "O_CLOEXEC", 0))
        except OSError:
            return None
    if os.path.isdir(path) and not os.path.islink(path):
        return None
    descriptor = _open_append(path)
    return _open_append(path) if descriptor is None else descriptor


def append_log(path: PathLike, text: str) -> None:
    """Append ``text`` to the console log; a log that cannot be written never stops what it tells about."""
    descriptor = open_log(path)
    if descriptor is None:
        return
    try:
        with os.fdopen(descriptor, "ab") as stream:
            stream.write(text.encode("utf-8", "replace"))
    except OSError:
        pass


def volume_folder(path: PathLike) -> Path:
    """``path`` as a folder of its own, made when it is missing. A link or a file at its name is set aside, never followed."""
    folder = Path(path)
    if folder.is_symlink() or (folder.exists() and not folder.is_dir()):
        refuse(folder, "it is not a folder")
    folder.mkdir(parents=True, exist_ok=True)
    return folder


def is_regular(path: PathLike) -> bool:
    """Whether ``path`` itself (not a link's target) is a regular file."""
    try:
        return stat.S_ISREG(os.lstat(path).st_mode)
    except OSError:
        return False


class RecentTokens:
    """The tokens already answered, newest last, bounded.

    A request is run once per token: a replay of any recent token is skipped,
    not only of the newest one. The newest ``PERSISTED`` ride along in the ack so
    a restart still recognises them.
    """

    CAPACITY = 256
    PERSISTED = 32

    def __init__(self, initial: Iterable[str] = ()):
        self._tokens: "OrderedDict[str, None]" = OrderedDict()
        for token in initial:
            self.add(token)

    @classmethod
    def from_ack(cls, ack: dict) -> "RecentTokens":
        recent = ack.get("recent_tokens") if isinstance(ack, dict) else None
        tokens = [item for item in recent if isinstance(item, str)][-cls.PERSISTED:] \
            if isinstance(recent, list) else []
        token = str((ack or {}).get("token") or "").strip() if isinstance(ack, dict) else ""
        if token:
            tokens.append(token)
        return cls(tokens)

    def add(self, token: Optional[str]) -> None:
        token = str(token or "").strip()[:MAX_TOKEN]
        if not token:
            return
        self._tokens[token] = None
        self._tokens.move_to_end(token)
        while len(self._tokens) > self.CAPACITY:
            self._tokens.popitem(last=False)

    def __contains__(self, token: object) -> bool:
        return isinstance(token, str) and token.strip() in self._tokens

    def __len__(self) -> int:
        return len(self._tokens)

    def persisted(self) -> list:
        return list(self._tokens)[-self.PERSISTED:]

    def persisted_with(self, token: str) -> list:
        """What ``persisted`` would be after ``add(token)``, without adding it."""
        others = [item for item in self._tokens if item != token]
        return (others + [token])[-self.PERSISTED:]
