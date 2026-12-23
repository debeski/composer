"""``DLUX_GOOGLE_*`` and ``DLUX_APPLE_*``: pass the sign-in values to the app, and mount Apple's key file.

DjangoLux 1.19 reads both providers' values from the environment of ``web`` (which
shows the buttons) and ``worker`` (which makes the exchange); no other service needs
them. Apple's key is a file: the variable holds its path in the container, and its
host side is the file of the same name in ``.secrets/``::

      - ./.secrets/signin-apple.p8:/etc/dlux/signin-apple.p8:ro

The first DjangoLux 1.19 betas named them ``DLUX_SIGNIN_*`` (``RENAMED``): ``migrate``
renames those lines in web and worker, and ``check`` names an old name the secrets file
still sets. Nothing is said or changed while the secrets file sets none of them. Only the
two services' own ``environment:`` and ``volumes:`` are edited, in a form ``compose_edit``
reads, and ``migrate`` writes nothing unless the resolved stack differs in these variables
and this mount alone. The original is archived under
``.xclude/composer-check/<UTC>/signin-env/`` and nothing is recreated. A mount is added
only when the file is there: Docker makes a folder in the place of a missing one.
"""

from __future__ import annotations

import re
from pathlib import Path, PurePosixPath
from typing import Any, Dict, Iterable, List, Mapping, Optional, Sequence, Tuple

from . import compose_edit
from .dlux_key_env import _environment
from .dlux_runtime_access import _mounts
from .safe_files import read_stack_text
from .stack_cleanup import StackCleanupError, _project_file
from .stack_schema import preview_diff
from .worker_migration import _services, _span

KEY_FILE = "DLUX_APPLE_KEY_FILE"
CLIENT_SECRET = "DLUX_GOOGLE_SECRET"
KEYS = (
    "DLUX_GOOGLE_ID", CLIENT_SECRET,
    "DLUX_APPLE_ID", "DLUX_APPLE_TEAM", "DLUX_APPLE_KEY_ID", KEY_FILE,
)
#: The names of DjangoLux 1.19.0b1 and b2, which no release reads.
RENAMED = {
    "DLUX_SIGNIN_GOOGLE_CLIENT_ID": "DLUX_GOOGLE_ID",
    "DLUX_SIGNIN_GOOGLE_CLIENT_SECRET": "DLUX_GOOGLE_SECRET",
    "DLUX_SIGNIN_APPLE_CLIENT_ID": "DLUX_APPLE_ID",
    "DLUX_SIGNIN_APPLE_TEAM_ID": "DLUX_APPLE_TEAM",
    "DLUX_SIGNIN_APPLE_KEY_ID": "DLUX_APPLE_KEY_ID",
    "DLUX_SIGNIN_APPLE_KEY_FILE": "DLUX_APPLE_KEY_FILE",
}
READERS = ("web", "worker")
#: The first DjangoLux that reads them.
FLOOR = (1, 19, 0)
CONTAINER_FOLDER = "/etc/dlux"
HOST_FOLDER = ".secrets"
EXAMPLE = f"{CONTAINER_FOLDER}/signin-apple.p8"

_BESIDE = ("DLUX_KEY", "DJANGO_SECRET_KEY")
_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*$")


def in_use(environment: Mapping[str, Any]) -> List[str]:
    """The sign-in variables the secrets file or the environment sets."""
    return [key for key in KEYS if str(environment.get(key) or "").strip().strip("'\"").strip()]


def old_names(environment: Mapping[str, Any]) -> List[str]:
    """The beta names the secrets file still sets, which nothing reads."""
    return [key for key in RENAMED if str(environment.get(key) or "").strip().strip("'\"").strip()]


def _rename(block: str) -> str:
    """``block`` with the beta names in its ``environment:`` spelled as the release names.

    A beta name beside its release name is dropped: nothing reads it.
    """
    found = compose_edit.environment(block)
    if found is None:
        return block
    lines = block.splitlines(keepends=True)
    dropped = set()
    for entry in found.entries:
        if entry.name not in RENAMED and entry.name not in KEYS:
            continue
        renamed = re.sub(rf"(\$\{{?)({'|'.join(RENAMED)})\b", lambda m: m.group(1) + RENAMED[m.group(2)], lines[entry.start])
        if entry.name in RENAMED:
            renamed = re.sub(rf"\b{entry.name}\b", RENAMED[entry.name], renamed, count=1)
        if renamed == lines[entry.start]:
            continue
        if not entry.plain:
            return block
        if RENAMED.get(entry.name) in found.names:
            dropped.add(entry.start)
        lines[entry.start] = renamed
    return "".join(line for index, line in enumerate(lines) if index not in dropped)


def key_path(environment: Mapping[str, Any]) -> str:
    return str(environment.get(KEY_FILE) or "").strip().strip("'\"").strip()


def host_file(path: str) -> str:
    """``.secrets/<name>`` for a key path Composer can mount, else ``""``."""
    pure = PurePosixPath(path)
    return f"{HOST_FOLDER}/{pure.name}" if str(pure.parent) == CONTAINER_FOLDER and _NAME.match(pure.name) else ""


def missing_services(model: Mapping[str, Any], wanted: Sequence[str]) -> List[str]:
    """The readers in the resolved Compose model that are not passed every variable in ``wanted``."""
    services = model.get("services") if isinstance(model.get("services"), dict) else {}
    return [
        name for name in READERS
        if name in services and not set(wanted) <= set(_environment(services[name]))
    ]


def unmounted_services(model: Mapping[str, Any], path: str) -> List[str]:
    """The readers with no mount that holds ``path``."""
    services = model.get("services") if isinstance(model.get("services"), dict) else {}

    def holds(target: str) -> bool:
        target = target.rstrip("/")
        return bool(target) and (path == target or path.startswith(target + "/"))

    return [
        name for name in READERS
        if name in services and not any(holds(target) for _, _, target in _mounts(services[name] or {}))
    ]


def _beside(block: str):
    """``(environment, the last plain entry of _BESIDE)`` of the service ``block``."""
    found = compose_edit.environment(block)
    entries = [entry for entry in found.entries if entry.name in _BESIDE and entry.plain] if found else []
    return found, entries[-1] if entries else None


def _add_variables(block: str, passed: Iterable[str] = ()) -> str:
    found, beside = _beside(block)
    wanted = [key for key in KEYS if beside and key not in found.names and key not in passed]
    if not wanted:
        return block
    return compose_edit.insert_after(block, beside, [found.line(key, f"${{{key}:-}}") for key in wanted])


def _add_mount(block: str, source: str, target: str) -> str:
    """``block`` with the key file mounted: the scaffold's commented line, or a new last entry."""
    entry = f"- ./{source}:{target}:ro"
    if re.search(rf"(?m)^[ \t]+-[^\n]*:{re.escape(target)}(?::|[\"']?[ \t]*$)", block):
        return block
    if re.search(rf"(?m)^[ \t]+target:[ \t]*[\"']?{re.escape(target)}[\"']?[ \t]*$", block):
        return block
    lines = block.splitlines(keepends=True)
    place = compose_edit.child(block.splitlines(), "volumes")
    if place is None:
        return block
    at, end, value = place
    value = value.split("#", 1)[0].strip()
    # An override that only adds mounts inherits the one in the base file.
    if value not in ("", "!override") or not (value or _beside(block)[1]):
        return block
    following = next((index for index in range(end, len(lines)) if compose_edit.is_content(lines[index])), len(lines))
    items = [index for index in range(at + 1, end) if compose_edit.is_content(lines[index])]
    if not items or not lines[items[0]].strip().startswith("- "):
        return block
    indent = lines[items[0]][:compose_edit.depth(lines[items[0]])]
    for index in range(at + 1, following):
        if re.fullmatch(rf"[ ]+#[ ]*{re.escape(entry)}[ ]*\n?", lines[index]):
            lines[index] = f"{indent}{entry}\n"
            return "".join(lines)
    if not lines[end - 1].endswith("\n"):
        lines[end - 1] += "\n"
    return "".join(lines[:end] + [f"{indent}{entry}\n"] + lines[end:])


def _apply(
    contents: str, source: str = "", target: str = "", passed: Optional[Mapping[str, Iterable[str]]] = None,
) -> Tuple[str, List[str]]:
    """``(contents, services)`` with the variables, and the key's mount when ``source`` is given. Idempotent.

    ``passed``: per service, the variables another file of the stack already gives it.
    """
    present = _services(contents)
    spans = sorted((span, name) for name in READERS if name in present and (span := _span(contents, name)) is not None)
    changed: List[str] = []
    for (start, end), name in reversed(spans):
        block = contents[start:end]
        updated = _add_variables(_rename(block), (passed or {}).get(name, ()))
        if source:
            updated = _add_mount(updated, source, target)
        if updated != block:
            contents = contents[:start] + updated + contents[end:]
            changed.insert(0, name)
    return contents, changed


def _named(contents: str) -> Dict[str, set]:
    """Per reader, the variables its own ``environment:`` in ``contents`` names."""
    names: Dict[str, set] = {}
    for name in READERS:
        span = _span(contents, name) if name in _services(contents) else None
        found = compose_edit.environment(contents[span[0]:span[1]]) if span else None
        if found:
            names[name] = {RENAMED.get(key, key) for key in found.names}
    return names


def _plan(root: Path, compose_files: Sequence[str], environment: Mapping[str, Any], strict: bool):
    updates: Dict[Path, str] = {}
    services: List[str] = []
    if not in_use(environment) and not old_names(environment):
        return updates, services
    target = key_path(environment)
    source = host_file(target)
    if source and not (root / source).is_file():
        source = ""
    originals: Dict[Path, str] = {}
    for value in compose_files:
        try:
            path = _project_file(root, value)
        except StackCleanupError:
            if strict:
                raise
            continue
        originals[path] = read_stack_text(path)
    named = {path: _named(text) for path, text in originals.items()}
    for path, original in originals.items():
        passed = {
            name: set().union(*(names.get(name, set()) for other, names in named.items() if other != path))
            for name in READERS
        }
        candidate, changed = _apply(original, source, target, passed)
        if candidate != original:
            updates[path] = candidate
            services += [name for name in changed if name not in services]
    return updates, services


def preview(project_root, compose_files: Sequence[str], environment: Mapping[str, Any]) -> Dict[str, Any]:
    root = Path(project_root).resolve()
    updates, services = _plan(root, compose_files, environment, strict=False)
    return {
        "files": sorted(str(path.relative_to(root)) for path in updates),
        "services": services,
        "diff": preview_diff(root, updates) if updates else "",
    }


def _only_these(target: str):
    """Accept the sign-in variables in web and worker, and one more mount at ``target``."""
    def allowed(change) -> bool:
        path, before, after = change
        service, name = compose_edit.variable(change)
        if name:
            fresh = before is compose_edit.ABSENT or not before
            return service in READERS and (name in RENAMED or (name in KEYS and fresh))
        if len(path) == 3 and path[0] == "services" and path[1] in READERS and path[2] == "volumes" and target:
            before = before if isinstance(before, list) else []
            added = [mount for mount in after if mount not in before] if isinstance(after, list) else []
            return (len(added) == 1 and len(after) == len(before) + 1
                    and all(mount in after for mount in before)
                    and isinstance(added[0], dict) and added[0].get("target") == target)
        return False

    return allowed


def migrate(
    project_root, compose_files: Sequence[str], environment: Mapping[str, Any], *, command_runner=None,
) -> Dict[str, Any]:
    root = Path(project_root).resolve()
    updates, services = _plan(root, compose_files, environment, strict=True)
    result: Dict[str, Any] = {
        "applied": False,
        "files": sorted(str(path.relative_to(root)) for path in updates),
        "services": services,
        "backup_root": "",
    }
    if not updates:
        return result
    try:
        result["backup_root"] = compose_edit.guarded_write(
            root, compose_files, updates, "signin-env", _only_these(key_path(environment)),
            environment=environment, command_runner=command_runner,
        )
    except StackCleanupError as exc:
        raise StackCleanupError(f"{exc} {by_hand()}") from exc
    result["applied"] = True
    return result


def by_hand() -> str:
    return (
        "Add the lines by hand to the environment of web and worker: "
        + ", ".join(f"'{key}: ${{{key}:-}}'" for key in KEYS)
        + " (in a list, '- NAME=${NAME:-}')."
    )
