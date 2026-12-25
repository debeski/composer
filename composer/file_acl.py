"""The access list (POSIX ACL) of a file: what `setfacl` grants beyond the mode. Read, and carried to a file that replaces another.

With an access list, the group bits of the mode are its mask, not what the group may do.
"""

import os
import struct
from typing import List, Tuple

ATTRIBUTE = "system.posix_acl_access"
USER, GROUP_OBJ, GROUP, MASK, OTHER = 0x02, 0x04, 0x08, 0x10, 0x20

Entry = Tuple[int, int, int]


def read(target) -> List[Entry]:
    """``[(tag, permissions, id)]`` of a path or descriptor; [] without a list, or where the system has none."""
    try:
        raw = os.getxattr(target, ATTRIBUTE)
    except (AttributeError, OSError):
        return []
    if len(raw) < 4 or (len(raw) - 4) % 8 or struct.unpack_from("<I", raw)[0] != 2:
        return []
    return list(struct.iter_unpack("<HHI", raw[4:]))


def opens_to(entries: List[Entry]) -> Tuple[bool, bool]:
    """``(a group, other users)`` may read or write, by the list. A user named in it was let in on purpose."""
    mask = next((permissions for tag, permissions, _ in entries if tag == MASK), 7)
    return (
        any(permissions & mask for tag, permissions, _ in entries if tag in (GROUP_OBJ, GROUP)),
        any(permissions for tag, permissions, _ in entries if tag == OTHER),
    )


def carry_users(entries: List[Entry], descriptor: int) -> None:
    """Give a new file the users ``entries`` names, and nobody else beside its owner. Best effort."""
    mask = next((permissions for tag, permissions, _ in entries if tag == MASK), 7)
    kept = [
        (tag, permissions if tag not in (GROUP_OBJ, OTHER) else 0, who)
        for tag, permissions, who in entries if tag != GROUP
    ]
    if not mask or not any(tag == USER for tag, _, _ in kept):
        return
    try:
        os.setxattr(descriptor, ATTRIBUTE, struct.pack("<I", 2) + b"".join(struct.pack("<HHI", *e) for e in kept))
    except (AttributeError, OSError):
        pass
