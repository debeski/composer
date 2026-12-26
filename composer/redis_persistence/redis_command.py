"""The redis-server command as a list of words: which persistence it asks for, and the same command with snapshots on and the append-only file off."""

from __future__ import annotations

import shlex
from pathlib import Path
from typing import List, Optional, Sequence

from ..stack_cleanup import StackCleanupError

SERVICE = "redis"
AOF, RDB, CUSTOM, DEFAULT = "aof", "rdb", "custom", "default"
SNAPSHOT = ("--save", "60", "1")
KEEP_WRITING = ("--stop-writes-on-bgsave-error", "no")
#: Flags that only mean something with an append-only file; dropped with it.
AOF_FLAGS = ("--appendfsync",)


class RedisPersistenceError(StackCleanupError):
    """The redis command is not in a shape this rewrite recognizes."""


def command_tokens(command) -> Optional[List[str]]:
    """The command as a token list (a string is split like Compose splits it), or None."""
    if command is None:
        return None
    if isinstance(command, str):
        try:
            return shlex.split(command)
        except ValueError:
            return command.split()
    if isinstance(command, (list, tuple)):
        return [str(token) for token in command]
    return None


def _option(tokens: Sequence[str], name: str) -> Optional[str]:
    """The value after the last ``name`` in ``tokens``, or None."""
    value = None
    for index, token in enumerate(tokens):
        if token == name and index + 1 < len(tokens):
            value = tokens[index + 1]
    return value


def classify(command) -> str:
    """``aof``, ``rdb``, ``custom`` (a configuration file or another program) or ``default`` (no command)."""
    tokens = command_tokens(command)
    if not tokens:
        return DEFAULT
    if Path(tokens[0]).name != "redis-server":
        return CUSTOM
    value = _option(tokens, "--appendonly")
    if value is None:
        # redis-server's own default is off, but a configuration file can turn it on.
        return CUSTOM if any(token.endswith(".conf") for token in tokens[1:]) else RDB
    return AOF if value.strip().lower() == "yes" else RDB


def stops_writing(command) -> bool:
    """Does a generated snapshot command leave out what to do when a snapshot fails? Redis then refuses writes."""
    tokens = command_tokens(command) or []
    return (
        classify(tokens) == RDB and _option(tokens, "--appendonly") is not None
        and bool((_option(tokens, "--save") or "").strip()) and KEEP_WRITING[0] not in tokens
    )


def without_keep_writing(tokens: Sequence[str]) -> List[str]:
    tokens = list(tokens)
    for index in range(len(tokens) - 1):
        if tuple(tokens[index:index + 2]) == KEEP_WRITING:
            return tokens[:index] + tokens[index + 2:]
    return tokens


def _keep_writing(tokens: Sequence[str]) -> List[str]:
    """``tokens`` with ``KEEP_WRITING`` after the last ``--save`` and its values, unless they already say."""
    tokens = list(tokens)
    if not stops_writing(tokens):
        return tokens
    end = len(tokens) - tokens[::-1].index("--save")
    while end < len(tokens) and not tokens[end].startswith("--"):
        end += 1
    return tokens[:end] + list(KEEP_WRITING) + tokens[end:]


def _without_save(tokens: Sequence[str]) -> List[str]:
    """``tokens`` without any ``--save`` and its values."""
    result: List[str] = []
    dropping = False
    for token in tokens:
        dropping = token == "--save" or (dropping and not token.startswith("--"))
        if not dropping:
            result.append(token)
    return result


def keeps_nothing(command) -> bool:
    """Neither the append-only file nor snapshots: the data is gone when redis stops."""
    tokens = command_tokens(command) or []
    saves = _option(tokens, "--save")
    return classify(tokens) == RDB and saves is not None and not saves.strip()


def rdb_tokens(tokens: Sequence[str]) -> List[str]:
    """``tokens`` with the append-only file off and a snapshot every minute, every other flag kept."""
    saves = _option(tokens, "--save")
    if classify(tokens) == AOF and saves is not None and not saves.strip():
        # Snapshots off beside the append-only file: without that file nothing would be kept.
        tokens = _without_save(tokens)
    result: List[str] = []
    skip = 0
    has_save = "--save" in tokens
    for index, token in enumerate(tokens):
        if skip:
            skip -= 1
            continue
        if token in AOF_FLAGS and index + 1 < len(tokens):
            skip = 1
            continue
        if token == "--appendonly" and index + 1 < len(tokens):
            result += ["--appendonly", "no"]
            if not has_save:
                result += list(SNAPSHOT)
                has_save = True
            skip = 1
            continue
        result.append(token)
    return _keep_writing(result)
