"""The secrets file, read the way ``docker run --env-file`` reads it.

``./start.sh`` hands the file to Docker, so what Docker makes of it is what the
containers get. ``composer-executor`` reads the same file itself and has to reach
the same values: quotes and spaces after ``=`` belong to the value, ``#`` starts a
comment only at the start of a line, and the last line of a repeated key counts.
"""

from typing import Dict, List, Mapping


def parse(text: str) -> Dict[str, str]:
    values: Dict[str, str] = {}
    for line in text.removeprefix("\ufeff").split("\n"):
        line = line.removesuffix("\r").lstrip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        values[key.strip()] = value
    return values


def is_quoted(value: str) -> bool:
    value = value.strip()
    return len(value) > 1 and value[0] == value[-1] and value[0] in "'\""


def quoted(values: Mapping[str, str]) -> List[str]:
    """The names whose whole value stands in quotes."""
    return [name for name, value in values.items() if is_quoted(value)]
