"""Small edits to a Compose file that change exactly what they mean to change.

Composer has no YAML library, so an edit is made on the text. Two things keep it
from changing anything else:

- ``environment`` reads a service's own ``environment:`` key by its place in the
  service block, and only in the shapes a line can be added to: one entry per line,
  as a mapping or a list. Anything else (``{...}``, a value on the next line, a name
  given twice) is not read, and the caller then asks for the line by hand.
- ``guarded_write`` resolves the stack with ``docker compose config`` before and
  after the edit and refuses the edit when anything differs that the caller did not
  name. A refused edit leaves every file as it was.
"""

from __future__ import annotations

import re
import shutil
import subprocess
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, List, Mapping, NamedTuple, Optional, Sequence, Tuple

from .stack_cleanup import StackCleanupError, _archive_root, _compose_model, _project_file, _stage_candidate
from .stack_schema import ensure_writable, write_updates

MAP, LIST = "map", "list"
ABSENT = object()
HOOKS = ("pre_start", "post_start", "pre_stop")

_CHILD = re.compile(r"""^([A-Za-z0-9_.-]+|"[^"]*"|'[^']*'):(?:[ ]+(.*))?$""")
_MAP_ENTRY = re.compile(r"""^(["']?)([A-Za-z_][A-Za-z0-9_]*)\1[ ]*:(?:[ ]+(.*))?$""")
_MERGE = re.compile(r"^<<[ ]*:(?:[ ]|$)")
_LIST_ENTRY = re.compile(r"""^-[ ]+(["']?)([A-Za-z_][A-Za-z0-9_]*)(?:=(.*))?$""")
_ANCHOR = re.compile(r"^&[A-Za-z0-9_.-]+$")
_COMMENT = re.compile(r"(?:^|[ \t]+)#.*$")
_ONE_LINE = re.compile(r"""^(?:"(?:[^"\\]|\\.)*"|'(?:[^']|'')*'|[^\s"'|>&*!%@`\[{#][^\n]*)?[ \t]*(?:#.*)?$""")


class Entry(NamedTuple):
    """One entry: its variable, its first line, the line after it, and whether it is one plain line."""

    name: str
    start: int
    stop: int
    plain: bool


class Environment(NamedTuple):
    form: str
    indent: str
    entries: Tuple[Entry, ...]

    def get(self, name: str) -> Optional[Entry]:
        return next((entry for entry in self.entries if entry.name == name), None)

    @property
    def names(self) -> set:
        return {entry.name for entry in self.entries if entry.name}

    def line(self, name: str, value: str) -> str:
        return f"{self.indent}- {name}={value}\n" if self.form == LIST else f"{self.indent}{name}: {value}\n"


def depth(line: str) -> int:
    return len(line) - len(line.lstrip(" "))


def is_content(line: str) -> bool:
    text = line.strip()
    return bool(text) and not text.startswith("#")


def child(lines: Sequence[str], key: str) -> Optional[Tuple[int, int, str]]:
    """``(line, line after it, what follows the colon)`` of the service block's own ``key``.

    ``lines[0]`` is the service's name. None when the key is missing, given twice, or
    the block is indented with tabs.
    """
    if any("\t" in line[:len(line) - len(line.lstrip())] for line in lines):
        return None
    first = next((index for index in range(1, len(lines)) if is_content(lines[index])), None)
    if first is None or depth(lines[first]) <= depth(lines[0]):
        return None
    level = depth(lines[first])
    found: List[Tuple[int, str]] = []
    others: List[int] = []
    for index in range(first, len(lines)):
        if not is_content(lines[index]) or depth(lines[index]) != level:
            continue
        match = _CHILD.match(lines[index].strip())
        if match is None:
            continue
        others.append(index)
        if match.group(1).strip("\"'") == key:
            found.append((index, (match.group(2) or "").strip()))
    if len(found) != 1:
        return None
    at, value = found[0]
    end = next((index for index in others if index > at), len(lines))
    while end - 1 > at and not is_content(lines[end - 1]):
        end -= 1
    return at, end, value


def environment(block: str) -> Optional[Environment]:
    """The service ``block``'s ``environment:``, or None when it is absent or in no shape a line fits."""
    lines = block.splitlines()
    place = child(lines, "environment")
    if place is None:
        return None
    at, end, value = place
    rest = _COMMENT.sub("", value).strip()
    if rest and not _ANCHOR.match(rest):
        return None
    body = [index for index in range(at + 1, end) if is_content(lines[index])]
    if not body:
        return None
    level = depth(lines[body[0]])
    listed = lines[body[0]].strip().startswith("- ")
    if level < depth(lines[at]) or (level == depth(lines[at]) and not listed):
        return None
    entries: List[Entry] = []
    for position, index in enumerate(body):
        text = lines[index].strip()
        if depth(lines[index]) > level:
            continue
        if depth(lines[index]) < level or text.startswith("- ") != listed:
            return None
        following = body[position + 1] if position + 1 < len(body) else None
        single = following is None or depth(lines[following]) <= level
        stop = next((later for later in body[position + 1:] if depth(lines[later]) <= level), end)
        match = (_LIST_ENTRY if listed else _MAP_ENTRY).match(text)
        if match is None:
            if not listed and not _MERGE.match(text):
                return None
            entries.append(Entry("", index, stop, False))
            continue
        scalar = text[1:].strip() if listed else (match.group(3) or "")
        entries.append(Entry(match.group(2), index, stop, single and bool(_ONE_LINE.match(scalar))))
    names = [entry.name for entry in entries if entry.name]
    if len(names) != len(set(names)):
        return None
    return Environment(MAP if not listed else LIST, " " * level, tuple(entries))


def insert_after(block: str, entry: Entry, new_lines: Iterable[str]) -> str:
    """``block`` with ``new_lines`` right after ``entry``, which must be ``plain``."""
    lines = block.splitlines(keepends=True)
    if not lines[entry.start].endswith("\n"):
        lines[entry.start] += "\n"
        added = list(new_lines)
        added[-1] = added[-1].rstrip("\n")
        return "".join(lines[:entry.start + 1] + added + lines[entry.start + 1:])
    return "".join(lines[:entry.start + 1] + list(new_lines) + lines[entry.start + 1:])


def by_hand(name: str, value: str, services: Sequence[str], beside: str = "") -> str:
    """The line to add where Composer does not edit the file itself."""
    place = f", beside {beside}" if beside else ""
    return (
        f"Add the line '{name}: {value}' by hand to the environment of {', '.join(services)}{place} "
        f"('- {name}={value}' in a list)."
    )


# --- Comparing the resolved stack ---------------------------------------------

Change = Tuple[Tuple[str, ...], Any, Any]


def _normalized(model: Mapping[str, Any]) -> Dict[str, Any]:
    """The model with every service's ``environment`` as a mapping."""
    result = dict(model)
    services = model.get("services")
    if isinstance(services, dict):
        result["services"] = {}
        for name, body in services.items():
            if isinstance(body, dict) and isinstance(body.get("environment"), list):
                pairs = (str(item).partition("=") for item in body["environment"])
                body = {**body, "environment": {key: value if sign else None for key, sign, value in pairs}}
            result["services"][name] = body
    return result


def _walk(path: Tuple[str, ...], old: Any, new: Any, found: List[Change]) -> None:
    if isinstance(old, dict) and isinstance(new, dict):
        for key in list(old) + [key for key in new if key not in old]:
            _walk(path + (str(key),), old.get(key, ABSENT), new.get(key, ABSENT), found)
    elif isinstance(old, list) and isinstance(new, list) and len(old) == len(new):
        for index, (before, after) in enumerate(zip(old, new)):
            _walk(path + (str(index),), before, after, found)
    elif old != new:
        found.append((path, old, new))


def changes(before: Mapping[str, Any], after: Mapping[str, Any]) -> List[Change]:
    """Every place two resolved models differ: ``(path, before, after)``, ``ABSENT`` for a missing side."""
    found: List[Change] = []
    _walk((), _normalized(before), _normalized(after), found)
    return found


def variable(change: Change) -> Tuple[str, str]:
    """``(service, variable)`` for a change to one environment variable; the service is ``""`` in a shared ``x-`` block.

    A service's hooks (``pre_start``) resolve with its environment, so they count as the service.
    """
    path = change[0]
    if len(path) == 6 and path[0] == "services" and path[2] in HOOKS and path[4] == "environment":
        return path[1], path[5]
    if len(path) == 4 and path[0] == "services" and path[2] == "environment":
        return path[1], path[3]
    if len(path) == 2 and path[0].startswith("x-"):
        return "", path[1]
    return "", ""


def variables_only(names: Iterable[str], services: Optional[Iterable[str]] = None) -> Callable[[Change], bool]:
    """Allow changes to the variables ``names``, in ``services`` (default: any) and in shared ``x-`` blocks."""
    names = frozenset(names)
    services = None if services is None else frozenset(services)

    def allowed(change: Change) -> bool:
        service, name = variable(change)
        return name in names and (not service or services is None or service in services)

    return allowed


def only(*keys: Tuple[str, ...], variables: Iterable[str] = ()) -> Callable[[Change], bool]:
    """Allow the schema stamp, ``variables``, and everything at or below each ``(service, ...)`` of ``keys``."""
    named = variables_only({"DLUX_STACK_SCHEMA", *variables})

    def allowed(change: Change) -> bool:
        path = change[0]
        return named(change) or any(path[:1] == ("services",) and path[1:len(key) + 1] == key for key in keys)

    return allowed


def compare(before: Mapping[str, Any], after: Mapping[str, Any], allowed: Callable[[Change], bool]) -> None:
    """Raise when the models differ in anything ``allowed`` does not accept. Names what would change, never a value."""
    other = [".".join(change[0]) for change in changes(before, after) if not allowed(change)]
    if other:
        shown = ", ".join(other[:4]) + (f" and {len(other) - 4} more" if len(other) > 4 else "")
        raise StackCleanupError(f"The change would also alter {shown}, so nothing was written.")


def checked_model(
    root: Path,
    sources: Sequence[Path],
    updates: Mapping[Path, str],
    allowed: Callable[[Change], bool],
    *,
    environment: Optional[Mapping[str, str]] = None,
    command_runner=None,
) -> Tuple[Dict[str, Any], Dict[str, Any]]:
    """``(before, after)``: the resolved stack without and with ``updates``. Raises when they differ elsewhere."""
    command_runner = command_runner or subprocess.run
    before = _compose_model(command_runner, root, sources, environment, "The Compose configuration as it is")
    staged: Dict[Path, Path] = {}
    try:
        for path in sources:
            if path in updates:
                staged[path] = _stage_candidate(path, updates[path])
        after = _compose_model(
            command_runner, root, [staged.get(path, path) for path in sources], environment,
            "The updated Compose configuration",
        )
    finally:
        for candidate in staged.values():
            if candidate.exists():
                candidate.unlink()
    compare(before, after, allowed)
    return before, after


def guarded_write(
    project_root,
    compose_files: Sequence[str],
    updates: Mapping[Path, str],
    archive_name: str,
    allowed: Callable[[Change], bool],
    *,
    environment: Optional[Mapping[str, str]] = None,
    command_runner=None,
) -> str:
    """Write ``updates`` when they change only what ``allowed`` accepts; the archive's path."""
    root = Path(project_root).resolve()
    ensure_writable(root, updates)
    if command_runner is None and not shutil.which("docker"):
        raise StackCleanupError("Docker is required to validate the updated Compose configuration.")
    sources = [_project_file(root, value) for value in compose_files]
    checked_model(root, sources, updates, allowed, environment=environment, command_runner=command_runner)
    archive = _archive_root(root)
    write_updates(root, updates, archive / archive_name)
    return str(archive)
