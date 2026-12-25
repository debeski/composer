"""Redis keeps RDB snapshots, not an append-only file.

The DjangoLux scaffold ran Redis with ``--appendonly yes --appendfsync everysec``.
A hard power-off or a killed Docker Desktop can leave the append-only file
half-written; Redis then refuses to start ("Bad file format reading the append
only file"), restarts for good, and the app cannot reach its cache or sessions.
An RDB snapshot is written to a temporary file and renamed only when complete, so
a crash leaves the previous good one. The cost is up to about a minute of cache
and sessions after a crash; the application's data is in Postgres.

Redis refuses every write once a snapshot fails, a full disk for example, and the
app then loses its cache and sign-in. The generated command turns that off
(``--stop-writes-on-bgsave-error no``); ``check --fix`` adds it to a generated
command that lacks it, and leaves an explicit value alone.

``check`` reads the resolved ``redis`` command (``classify``); ``check --fix``
rewrites it in the Compose file that sets it (``--appendonly no``, ``--save 60 1``
unless the command already has a ``--save`` with a value, and ``KEEP_WRITING``, every other flag kept), validated
and archived, and the lifecycle step recreates ``redis``. A Redis already
crash-looping on a damaged file has its append-only files moved aside, on its own
volume, by a one-off container with no network (``move_aside_argv``).
"""

from .compose_command import parse_command
from .damaged_file import AOF_ERROR, ARCHIVE_DIR, data_volume, move_aside_argv, moved_names
from .redis_command import (
    AOF, classify, CUSTOM, DEFAULT, RDB, rdb_tokens, RedisPersistenceError, SERVICE, stops_writing,
)
from .repair import migrate, plan, preview

__all__ = [
    "AOF", "AOF_ERROR", "ARCHIVE_DIR", "classify", "CUSTOM", "data_volume", "DEFAULT", "migrate", "move_aside_argv",
    "moved_names", "parse_command", "plan", "preview", "RDB", "rdb_tokens", "RedisPersistenceError", "SERVICE",
    "stops_writing",
]
