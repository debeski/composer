"""Brings the stack's schema stamps from 4 to 5 once worker is there, and says why an unstamped file stays unstamped."""

from __future__ import annotations

import re
from typing import Optional

from ..safe_files import read_stack_text
from ..stack_schema import has_env_stamp, read_stamps, restamp_secrets, restamp_step, STAMPED_FILES
from .project_files import DEV_OVERRIDE, older_layout
from .service_entries import _services, CELERY, WORKER

LEGACY_SCHEMA = 4
TARGET_SCHEMA = 5
#: The note ``migrate`` adds while the development override still names only celery.
DEV_WAITS_NOTE = (
    f"{DEV_OVERRIDE} overrides celery but not worker yet; run './start.sh -d check --fix' to mirror it."
)
STAMP_LINES = """\
  # The stack contract schema this file follows (see DjangoLux docs/stack-schema.md).
  DLUX_STACK_SCHEMA: "5"
"""
_X_ENVIRONMENT = re.compile(r"(?m)^x-environment:[ \t]*(&[\w-]+)?[ \t]*\n")


def _with_stamp(contents: str) -> Optional[str]:
    """``DLUX_STACK_SCHEMA: "5"`` added to the shared environment, or None."""
    match = _X_ENVIRONMENT.search(contents)
    if not match:
        return None
    position = match.end()
    if not match.group(1):
        anchor = re.match(r"(?:[ \t]*#[^\n]*\n|[ \t]*\n)*  &[\w-]+[ \t]*\n", contents[position:])
        if not anchor:
            return None
        position += anchor.end()
    return contents[:position] + STAMP_LINES + contents[position:]


def _lowest_stamp(text: str) -> Optional[int]:
    stamps = read_stamps(text)
    return min(stamps) if stamps else None


def _stamps(project_root, compose_files, sources, base, updates, notes) -> None:
    """Bring the stack's stamps to 5 once its compose file has worker.

    Files still stamped 4 are caught up on a compose file already stamped 5,
    such as a secrets file an earlier ``check --fix`` left behind. Every stamp
    in a file is rewritten, so a ``DLUX_STACK_SCHEMA`` value under a header
    comment is updated with it, and a compose file stamped 5 by a comment only
    gains the value DjangoLux reads.
    """
    base_text = updates.get(base) or read_stack_text(base)
    if not updates and not set(read_stamps(base_text)) <= {LEGACY_SCHEMA, TARGET_SCHEMA}:
        return
    # compose.dev.yml keeps its stamp while it still lacks the worker override.
    dev_file = (project_root / DEV_OVERRIDE).resolve()
    dev_waits = False
    if dev_file.is_file() and dev_file not in updates:
        dev_services = _services(read_stack_text(dev_file))
        dev_waits = CELERY in dev_services and WORKER not in dev_services
    for path in (*sources, *(project_root / relative for relative in STAMPED_FILES)):
        path = path.resolve()
        if not path.is_file() or (path == dev_file and dev_waits):
            continue
        restamped = restamp_step(updates.get(path, read_stack_text(path)), LEGACY_SCHEMA, TARGET_SCHEMA)
        if restamped is not None:
            updates[path] = restamped
    restamp_secrets(project_root, updates, LEGACY_SCHEMA, TARGET_SCHEMA)
    if dev_waits:
        notes.append(DEV_WAITS_NOTE)

    base_after = updates.get(base, base_text)
    stamp = _lowest_stamp(base_after)
    if stamp is not None:
        if stamp < TARGET_SCHEMA:
            notes.append(
                f"{base.name} stays stamped {stamp}: bring it to stack schema {LEGACY_SCHEMA} "
                "first, then run './start.sh check --fix' again."
            )
        elif not has_env_stamp(base_after):
            stamped = _with_stamp(base_after)
            if stamped is not None:
                updates[base] = stamped
            else:
                notes.append(
                    f"{base.name} is stamped {TARGET_SCHEMA} in a comment only and has no x-environment "
                    "anchor to carry the DLUX_STACK_SCHEMA value DjangoLux reads; add it by hand."
                )
        return
    reason = older_layout(project_root, compose_files, base_after)
    lagging = [
        relative for relative in STAMPED_FILES
        if (project_root / relative).is_file()
        and (_lowest_stamp(updates.get((project_root / relative).resolve())
                           or read_stack_text(project_root / relative)) or TARGET_SCHEMA)
        < TARGET_SCHEMA
    ]
    if not reason and lagging:
        reason = "older schema stamps remain on " + ", ".join(lagging)
    stamped = None if reason else _with_stamp(base_after)
    if stamped is not None:
        updates[base] = stamped
    else:
        notes.append(
            f"{base.name} stays unstamped: "
            + (reason or "it has no x-environment anchor to carry DLUX_STACK_SCHEMA")
            + "."
        )
