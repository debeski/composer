"""A DjangoLux from before 1.16, which ran its tasks in Celery: what its Updates card cannot do, and the way up from it.

One wording for the card, the gate before a deploy, `check` and the end of a start. Such a stack takes no current
release inline, and an image from 1.16 on needs a ``worker`` service the stack does not have. Only a run on the server
can add it: the resident pair sees the project read-only.
"""

from __future__ import annotations

from pathlib import Path
from typing import Optional, Sequence

from . import stack_files, worker_migration, wrappers

#: The first DjangoLux whose tasks run in ``worker``.
FLOOR = worker_migration.WORKER_FLOOR
DOCS = "docs/stack-migrations.md, a DjangoLux older than 1.16"
#: The first wrapper that knows ``update self``; ``self update`` works in every one.
_UPDATE_SELF_WRAPPER = 5


def is_old(version: Optional[Sequence[int]]) -> bool:
    return version is not None and tuple(version)[:3] < FLOOR


def self_update(root=".") -> str:
    """The command that updates Composer, in the words the project's own ``start.sh`` knows."""
    try:
        marker = wrappers.read_marker((Path(root) / "start.sh").read_text(encoding="utf-8", errors="replace"))
    except OSError:
        marker = None
    return "./start.sh update self" if marker is not None and marker >= _UPDATE_SELF_WRAPPER else "./start.sh self update"


def runs_celery_only(root, compose_files: Sequence[str]) -> bool:
    """Do the stack files still have ``celery`` and no ``worker``?"""
    return worker_migration.pending(str(root), compose_files or ["compose.yml"])["compose"]


def way_up(root=".", *, image_ready: bool = False) -> str:
    """What to run on the server, as the end of a sentence. ``image_ready``: the image at hand is on 1.16 or later."""
    first = "" if image_ready else "once the project has an image on DjangoLux 1.16.0 or later, "
    if stack_files.in_repository(root):
        return (
            f"{first}bring the worker service into the repository that owns these stack files ('./start.sh check --fix' in a "
            f"checkout, with the new image pulled there), then deploy ({DOCS})"
        )
    return (
        f"{first}make a backup, then run '{self_update(root)}', './start.sh update' (it adds worker before it starts the new "
        f"image) and './start.sh check --fix' on the server ({DOCS})"
    )


def card_text(running: str, newest: str, root=".") -> str:
    """For a card that shows an error as it is written and nothing else: no term it does not explain."""
    if stack_files.in_repository(root):
        todo = "Whoever deploys this site has to update it from its repository"
    else:
        todo = (
            f"Whoever runs the server can do it there, after a backup: {self_update(root)}, then ./start.sh update, then "
            "./start.sh check --fix"
        )
    return (
        f"DjangoLux {running} is far behind: {newest} is out, and this page cannot install it, neither here nor with "
        f"the image update. {todo}."
    )
