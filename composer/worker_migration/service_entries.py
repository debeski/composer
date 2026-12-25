"""Splits one service block into its keys with their comments, so a service can be copied or edited key by key."""

from __future__ import annotations

import re
from typing import List, Tuple

from ..stack_cleanup import StackCleanupError

WORKER = "worker"
CELERY = "celery"

_KEY = re.compile(r"^    ([A-Za-z0-9_.-]+):(?:[ \t]|$)")


class WorkerMigrationError(StackCleanupError):
    """The stack is not in a shape this migration recognizes."""


def _indent(line: str) -> int:
    return len(line) - len(line.lstrip(" "))


def _services(contents: str) -> set:
    from ..agent_installer import AgentInstallError, _service_names

    try:
        return _service_names(contents)
    except AgentInstallError:
        return set()


def _span(contents: str, service: str):
    from ..agent_installer import _service_block_span

    return _service_block_span(contents, service)


def _split_block(block: str) -> Tuple[str, List[List[str]], str]:
    """``(header, entries, trailer)`` of one service block.

    An entry is ``[key, text]``: one key of the service with the comment lines
    right above it. The trailer is what follows the last entry: blank lines and
    the next service's leading comments.
    """
    lines = block.splitlines(keepends=True)
    header, entries, pending = lines[0], [], []
    for line in lines[1:]:
        if not line.endswith("\n"):
            line += "\n"
        match = _KEY.match(line)
        stripped = line.strip()
        if match:
            entries.append([match.group(1), "".join(pending) + line])
            pending = []
        elif not stripped or (stripped.startswith("#") and _indent(line) <= 4):
            pending.append(line)
        elif entries:
            entries[-1][1] += "".join(pending) + line
            pending = []
        else:
            raise WorkerMigrationError(f"Unrecognized line in the service block: {stripped[:80]}")
    return header, entries, "".join(pending)


def _leading_comments_start(contents: str, start: int) -> int:
    """Where the service-level comments right above ``start`` begin."""
    index = start
    for line in reversed(contents[:start].splitlines(keepends=True)):
        if not line.startswith("  #"):
            break
        index -= len(line)
    return index


def _inline_value(entry: str) -> str:
    """The value written on an entry's key line (``*de``, ``{…}``), or ``""``."""
    line = next(line for line in entry.splitlines() if _KEY.match(line))
    return line.split(":", 1)[1].split(" #", 1)[0].strip()
