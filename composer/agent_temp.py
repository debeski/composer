"""DjangoLux wheels that older agents left in composer-agent's temporary folder.

Composer 1.3.7 to 1.12.5 downloaded the wheel into a new folder on every update
check and never removed it: about 0.4 GB a day at the default 15 minutes. The
folders sit in the container's own layer, so recreating composer-agent clears them.
"""

from typing import Callable, Optional, Tuple

from .dlux_release_source import CHECK_FOLDER_PREFIX

#: A younger folder may belong to a check that is still running.
MIN_AGE_SECONDS = 3600

_PROBE = f"""
import os, tempfile, time
count = size = 0
for entry in os.scandir(tempfile.gettempdir()):
    if not entry.name.startswith({CHECK_FOLDER_PREFIX!r}) or not entry.is_dir(follow_symlinks=False):
        continue
    if time.time() - entry.stat(follow_symlinks=False).st_mtime < {MIN_AGE_SECONDS}:
        continue
    count += 1
    size += sum(item.stat(follow_symlinks=False).st_size for item in os.scandir(entry.path))
print(count, size)
"""


def leftovers(run_command: Callable[..., Tuple[bool, str, str]], container: str) -> Optional[Tuple[int, int]]:
    """``(folders, bytes)`` left in ``container``, read only; None when it cannot say."""
    ok, out, _err = run_command(["docker", "exec", container, "python", "-c", _PROBE], timeout=30)
    if not ok:
        return None
    try:
        count, size = map(int, str(out).split())
    except ValueError:
        return None
    return count, size


def readable(size: int) -> str:
    return f"{size / 1e9:.1f} GB" if size >= 1e9 else f"{max(1, round(size / 1e6))} MB"
