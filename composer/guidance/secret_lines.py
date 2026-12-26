"""Reads and sets KEY=value lines in the secrets file: only the named lines change, and a value Docker's --env-file would misread is refused."""

from __future__ import annotations

import re
from pathlib import Path
from typing import Dict, Mapping, Optional

from .. import env_file
from ..stack_schema import secrets_file, write_updates

_UNSAFE_VALUE = re.compile(r"[\r\n\"'#\\]")


def secret_values(root) -> Optional[Dict[str, str]]:
    """The secrets file's ``KEY=value`` lines as written (quotes kept), or None when there is none."""
    path = secrets_file(root)
    if path is None:
        return None
    try:
        text = path.read_bytes().decode("utf-8", "surrogateescape")
    except OSError:
        return None
    return {name.removeprefix("export ").strip(): value.strip() for name, value in env_file.parse(text).items()}


def set_secret_values(root, values: Mapping[str, str]) -> Path:
    """Set ``KEY=value`` lines in the secrets file; return its path.

    The last line that sets a key is replaced, a missing key is added at the end,
    and every other byte stays as it was (line endings included). A value with a
    quote, ``#``, a backslash or a line break is refused: ``./start.sh`` hands
    the file to Docker's ``--env-file``, which keeps them as part of the value.

    Written the one way the secrets file is written (``stack_schema.write_updates``):
    a new file, 0600 (the mode DjangoLux writes it), renamed over the old one
    with the old file's owner. A crash leaves the old file or the new one, never half
    of either. Nothing is copied or logged.
    """
    path = secrets_file(root)
    if path is None:
        raise OSError("There is no secrets file (.env, secrets/.env or .secrets/.env) to write to.")
    text = _with_values(path, values)
    write_updates(Path(root).resolve(), {path: text}, Path(root).resolve() / ".xclude" / "composer-check")
    return path


def _with_values(path: Path, values: Mapping[str, str]) -> str:
    """The secrets file's text with ``values`` set; refuses a value ``--env-file`` would misread."""
    from ..stack_schema import line_ending

    for key, value in values.items():
        if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", key) or _UNSAFE_VALUE.search(str(value)):
            raise ValueError(f"Composer does not write {key} with that value; set it by hand.")
    newline = line_ending(path)
    lines = path.read_bytes().decode("utf-8", "surrogateescape").splitlines(keepends=True)
    for key, value in values.items():
        pattern = re.compile(rf"^([ \t]*(?:export[ \t]+)?){re.escape(key)}[ \t]*=")
        index = next((i for i in range(len(lines) - 1, -1, -1) if pattern.match(lines[i])), None)
        if index is None:
            if lines and not lines[-1].endswith(("\n", "\r")):
                lines[-1] += newline
            lines.append(f"{key}={value}{newline}")
            continue
        line = lines[index]
        body = line.rstrip("\r\n")
        prefix = pattern.match(line).group(1)
        lines[index] = f"{prefix}{key}={value}{line[len(body):] or ''}"
    return "".join(lines)
