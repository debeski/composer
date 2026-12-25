"""The DjangoLux each stack schema step needs, how far `check --fix` can go on a given release, and reading a stack schema refusal."""

from __future__ import annotations

import re
from typing import Dict, Optional, Tuple

from .. import media_migration, send_files, worker_migration
from ..versions import try_parse

#: ``{stack schema: the DjangoLux its check --fix step needs}``. Schema 3 (the
#: maintenance page) needs Composer's agent, not a DjangoLux release.
SCHEMA_STEP_FLOORS: Dict[int, Tuple[int, int, int]] = {
    4: tuple(media_migration.MEDIA_ACCESS_FLOOR),
    5: tuple(worker_migration.WORKER_FLOOR),
    6: tuple(send_files.FLOOR),
}
#: The steps ``check --fix`` takes on the DjangoLux of the image the Compose files
#: name once Docker has it (``worker``, which the deploy then starts). The others
#: change what the running stack serves at once, so they wait for the running
#: DjangoLux: that image is deployed first.
IMAGE_GATED_STEPS = frozenset({5})

# The refusal dlux_release_source.normalize_manifest words; tests pin the two together.
_REFUSAL_RE = re.compile(
    r"DjangoLux (?P<version>\S+) needs stack schema (?P<floor>\d+) "
    r"\((?:this stack is on (?P<stamp>\d+)|this stack is unstamped)\)"
)


def _triple(version) -> Optional[Tuple[int, int, int]]:
    if isinstance(version, tuple):
        return tuple(version[:3]) if len(version) >= 3 else None
    parsed = try_parse(str(version or ""))
    if parsed is None:
        return None
    release = tuple(parsed.release) + (0, 0, 0)
    return release[:3]


def _text(version: Tuple[int, int, int]) -> str:
    return ".".join(map(str, version))


def parse_refusal(message: str) -> Optional[dict]:
    """``{"version", "floor", "stamp"}`` from a stack schema refusal, or None."""
    match = _REFUSAL_RE.search(message or "")
    if not match:
        return None
    return {
        "version": match.group("version"),
        "floor": int(match.group("floor")),
        "stamp": int(match.group("stamp")) if match.group("stamp") else None,
        "summary": match.group(0) + ".",
    }


def reachable_schema(stamp: Optional[int], running) -> int:
    """The highest stack schema `check --fix` can bring a ``stamp`` stack to on ``running``."""
    # An unstamped stack predates stamping (schema 2 or older).
    schema = stamp if stamp is not None else 2
    running = _triple(running)
    while schema + 1 in SCHEMA_STEP_FLOORS or schema + 1 == 3:
        floor = SCHEMA_STEP_FLOORS.get(schema + 1)
        if floor is not None and (running is None or running < floor):
            break
        schema += 1
    return schema


def image_floor(reach: int, needed: int) -> Optional[Tuple[int, int, int]]:
    """The DjangoLux an image needs so `check --fix` can go from ``reach`` to ``needed``."""
    floors = [floor for schema, floor in SCHEMA_STEP_FLOORS.items() if reach < schema <= needed]
    return max(floors) if floors else None
