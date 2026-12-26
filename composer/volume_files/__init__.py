"""Folders and files of the runtime volume, used by an open folder instead of by a path.

Other services write the volume too, so a name on it can change its meaning between
two steps. Every path below the volume's root is opened one name after the other, never
through a link; what is made, read, moved or removed there goes by the descriptor of the
folder that was opened, and every new file is one nobody had made before. The root itself
is a mount point, the one name nobody else can change.

A path outside the volumes this process knows (``volume_root``) is an operator's own and
is used as it is written.
"""

from .files import clear, make_folders, new_file, open_file, replace_file, write_file
from .folders import (
    folder_again, open_folder, opened_folder, own_folder, reach, reached, refuse, set_aside, share, volume_folder,
)
from .moving import MAX_DEPTH, move_folder
from .refusals import log_refusal, LOG_REPEAT_SECONDS, PathLike, REFUSED_SUFFIX, set_aside_in
from .roots import DEFAULT_ROOT, for_children, is_on_a_volume, STATE_VARIABLE, volume_of, volume_root

__all__ = [
    "clear", "DEFAULT_ROOT", "folder_again", "for_children", "is_on_a_volume", "log_refusal", "LOG_REPEAT_SECONDS",
    "make_folders", "MAX_DEPTH", "move_folder", "new_file", "open_file", "open_folder", "opened_folder",
    "own_folder", "PathLike", "reach", "reached", "refuse", "REFUSED_SUFFIX", "replace_file", "set_aside",
    "set_aside_in", "share", "STATE_VARIABLE", "volume_folder", "volume_of", "volume_root", "write_file",
]
