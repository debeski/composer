"""Writing and reading files on a volume other services can write to, and host stack files.

The runtime volume is group-writable by the app services, so a name Composer is
about to write can already exist as a symlink someone else planted. A fixed temp
name (``.x.json.tmp``) opened with ``open("w")`` follows that link and writes
Composer's bytes wherever it points. These helpers never open a name that is
predictable: the temp file is created exclusively under a random name, and
reads refuse symlinks and anything that is not a regular file of bounded size.
"""

from .file_owner import can_chown, keep_owner, owner_for
from .host_files import (
    archive_stack_file, ensure_utf8, line_ending_of, make_stack_dirs, not_utf8_line, NotUtf8Error, read_stack_text,
    replace_keeps_owner, replace_stack_file, rewrite_stack_file,
)
from .shared_volume import (
    atomic_write_bytes, atomic_write_json, atomic_write_text, MAX_DOCUMENT_BYTES, read_bounded, read_tail,
)

__all__ = [
    "archive_stack_file", "atomic_write_bytes", "atomic_write_json", "atomic_write_text", "can_chown", "ensure_utf8",
    "keep_owner", "line_ending_of", "make_stack_dirs", "MAX_DOCUMENT_BYTES", "not_utf8_line", "NotUtf8Error",
    "owner_for", "read_bounded", "read_stack_text", "read_tail", "replace_keeps_owner", "replace_stack_file",
    "rewrite_stack_file",
]
