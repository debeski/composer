"""A damaged append-only file: Redis's words for it, the volume it is on, and the one-off container that moves it aside."""

from __future__ import annotations

import re
from typing import Any, List, Mapping, Optional, Sequence, Tuple

from ..container_names import container_flags
from .redis_command import _option, command_tokens, RedisPersistenceError, SERVICE

ARCHIVE_DIR = "aof-archive"
DATA_DIR = "/data"

#: Redis's own words for an append-only file it cannot load (7.x and older).
AOF_ERROR = re.compile(
    r"bad file format reading the append only file"
    r"|unrecoverable error reading the append only file"
    r"|\baof\b[^\n]*\bis not valid"
    r"|invalid aof manifest|aof manifest[^\n]*(?:invalid|malformed|corrupt)"
    r"|redis-check-aof",
    re.IGNORECASE,
)

_SAFE_NAME = re.compile(r"^[A-Za-z0-9._-]+$")


def aof_names(tokens: Optional[Sequence[str]]) -> Tuple[str, str]:
    """``(append-only directory, append-only file)`` names under Redis's data directory."""
    tokens = list(tokens or [])
    names = (_option(tokens, "--appenddirname") or "appendonlydir", _option(tokens, "--appendfilename") or "appendonly.aof")
    for name in names:
        if not _SAFE_NAME.fullmatch(name) or name in (".", ".."):
            raise RedisPersistenceError(f"Composer does not move an append-only file named {name!r}; move it by hand.")
    return names


def data_dir(tokens: Optional[Sequence[str]]) -> str:
    return _option(list(tokens or []), "--dir") or DATA_DIR


# --- A damaged append-only file -------------------------------------------------

#: Run as ``sh -c SCRIPT sh DATA STAMP DIRNAME FILENAME``: moves what exists into
#: ``DATA/aof-archive/STAMP/``, on the same volume. Nothing is deleted.
MOVE_ASIDE = """set -e
dest="$1/aof-archive/$2"
mkdir -p "$dest"
moved=""
for name in "$3" "$4"; do
  if [ -e "$1/$name" ]; then mv "$1/$name" "$dest/"; moved="$moved $name"; fi
done
echo "moved:$moved"
"""


def move_aside_argv(volume: str, image: str, stamp: str, target: str, tokens) -> List[str]:
    """``docker run`` argv that moves the append-only files on ``volume`` aside, with no network."""
    directory, filename = aof_names(command_tokens(tokens))
    if not _SAFE_NAME.fullmatch(stamp):
        raise RedisPersistenceError(f"Unexpected archive name {stamp!r}.")
    return [
        "docker", "run", "--rm", "--network", "none", "--pull", "never", "--entrypoint", "sh",
        "-v", f"{volume}:{target}", *container_flags("redis-repair"), image,
        "-c", MOVE_ASIDE, "sh", target, stamp, directory, filename,
    ]


def moved_names(output: str) -> List[str]:
    for line in reversed(str(output or "").splitlines()):
        if line.startswith("moved:"):
            return line[len("moved:"):].split()
    return []


def data_volume(model: Mapping[str, Any], tokens) -> Tuple[str, str]:
    """``(Docker volume name, mount target)`` of the named volume redis keeps its data on, or ``("", "")``."""
    services = model.get("services") if isinstance(model.get("services"), dict) else {}
    redis = services.get(SERVICE) if isinstance(services.get(SERVICE), dict) else {}
    directory = data_dir(command_tokens(tokens))
    declared = model.get("volumes") if isinstance(model.get("volumes"), dict) else {}
    for mount in redis.get("volumes") or []:
        if not isinstance(mount, dict) or mount.get("type") != "volume" or mount.get("target") != directory:
            continue
        source = str(mount.get("source") or "")
        definition = declared.get(source) if isinstance(declared.get(source), dict) else {}
        return str(definition.get("name") or source), directory
    return "", ""
