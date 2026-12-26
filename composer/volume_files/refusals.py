"""What is refused on the volume: one log line, and the entry renamed out of the way."""

from __future__ import annotations

import os
import time
from collections import OrderedDict
from typing import Optional, Tuple, Union

PathLike = Union[str, os.PathLike]
#: A refused entry is renamed to ``<name>.refused`` beside it.
REFUSED_SUFFIX = ".refused"
#: The same refusal is logged again only after this many seconds.
LOG_REPEAT_SECONDS = 300.0
_logged: "OrderedDict[Tuple[str, str], float]" = OrderedDict()
_LOGGED_MAX = 256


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
