"""Who the app runs as and which mode bits it needs on one entry of its data. Also the shared umask and file mode of the runtime volume; nothing here touches Docker."""

from __future__ import annotations

import os
import stat
from typing import Optional, Tuple

APP_UID = 10001
APP_GID = 0

READ, WRITE, SEARCH = 4, 2, 1
#: DjangoLux's ``mount_access`` gate exits with this when the app cannot use its data.
GATE_EXIT = 78

# The runtime contract's 0775 directories and 0664 files: composer-agent (uid 0,
# no capabilities) and a non-root app reach each other's entries through group 0.
SHARED_UMASK = 0o002
SHARED_FILE_MODE = 0o664


def share_runtime_dirs(*paths) -> None:
    """Give group 0 write on runtime-volume directories this process owns.

    A fresh volume's root is created by Docker at 0755, owned by root; the
    resident agent owns it and may open it to the app. Anything it does not own
    is left to ``check --fix``.
    """
    for path in paths:
        try:
            st = os.stat(path)
            if st.st_uid == os.geteuid() and stat.S_ISDIR(st.st_mode) and stat.S_IMODE(st.st_mode) & 0o070 != 0o070:
                os.chmod(path, stat.S_IMODE(st.st_mode) | 0o070)
        except OSError:
            continue


# ── identity ────────────────────────────────────────────────────────────────


def parse_user(value: str) -> Tuple[str, Optional[int], Optional[int]]:
    """Read an image's ``Config.User``: ``("root"|"user"|"named", uid, gid)``.

    An empty or ``0`` user is root. ``uid:gid`` and a bare ``uid`` (Docker then
    uses group 0 for a uid without a passwd entry, which is what DjangoLux
    images use) are numeric. A name cannot be resolved without the image's
    passwd file, so it is reported rather than guessed.
    """
    raw = str(value or "").strip()
    if not raw:
        return "root", 0, 0
    user, _, group = raw.partition(":")
    if user in {"0", "root"}:
        return "root", 0, 0
    if not user.isdigit() or (group and not group.isdigit()):
        return "named", None, None
    return "user", int(user), int(group) if group else 0


# ── the rule ────────────────────────────────────────────────────────────────


def allowed(st, uid: int, gid: int, want: int) -> bool:
    if uid == 0:
        return True
    if st.st_uid == uid:
        bits = (st.st_mode >> 6) & 7
    elif st.st_gid == gid:
        bits = (st.st_mode >> 3) & 7
    else:
        bits = st.st_mode & 7
    return bits & want == want


def needs(st, role: str, read_only: bool, parts: Tuple[str, ...] = ()) -> int:
    """The bits the app needs on one entry; ``parts`` is its path below the mount root."""
    is_dir = stat.S_ISDIR(st.st_mode)
    if read_only:
        return READ | SEARCH if is_dir else READ
    if role == "runtime":
        if is_dir:
            writes = len(parts) <= 1 or parts[:1] == ("state",)
            return READ | WRITE | SEARCH if writes else READ | SEARCH
        return READ
    if is_dir:
        return READ | WRITE | SEARCH
    return READ | WRITE if role == "logs" else READ


def planned(st, uid: int, gid: int, want: int) -> Optional[Tuple[Optional[int], int]]:
    """``(new_gid or None, new_mode)`` that grants ``want``, or None when nothing is needed."""
    if allowed(st, uid, gid, want):
        return None
    mode = stat.S_IMODE(st.st_mode)
    if st.st_uid == uid:
        return None, mode | (want << 6)
    return (None if st.st_gid == gid else gid), mode | (want << 3)


def _describe(want: int) -> str:
    return "".join(letter for bit, letter in ((READ, "r"), (WRITE, "w"), (SEARCH, "x")) if want & bit)
