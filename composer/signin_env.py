"""``DLUX_GOOGLE_*`` and ``DLUX_APPLE_*``: pass the sign-in values to the app, and mount Apple's key file.

DjangoLux 1.19 reads both providers' values from the environment of ``web`` (which
shows the buttons) and ``worker`` (which makes the exchange); no other service needs
them. Apple's key is a file: the variable holds its path in the container, and its
host side is the file of the same name in ``.secrets/``::

      - ./.secrets/signin-apple.p8:/etc/dlux/signin-apple.p8:ro

The first DjangoLux 1.19 betas named them ``DLUX_SIGNIN_*`` (``RENAMED``): ``migrate``
renames those lines in web and worker, and ``check`` names an old name the secrets file
still sets. Nothing is said or changed while the secrets file sets none of them. ``preview`` and
``migrate`` add lines only, archive the original under
``.xclude/composer-check/<UTC>/signin-env/`` and recreate nothing. A mount is added
only when the file is there: Docker makes a folder in the place of a missing one.
"""

from __future__ import annotations

import re
from pathlib import Path, PurePosixPath
from typing import Any, Dict, List, Mapping, Sequence, Tuple

from .dlux_key_env import _environment
from .dlux_runtime_access import _mounts
from .stack_cleanup import StackCleanupError, _archive_root, _project_file
from .stack_schema import ensure_writable, preview_diff, write_updates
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

_BESIDE = re.compile(
    r"""(?m)^([ \t]+)(-[ \t]*)?["']?(?:DLUX_KEY|DJANGO_SECRET_KEY)["']?[ \t]*[:=][^\n]*$"""
)
_VOLUMES = re.compile(r"(?m)^([ \t]+)volumes:([ \t]*!override)?[ \t]*(?:#[^\n]*)?$")
_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*$")


def in_use(environment: Mapping[str, Any]) -> List[str]:
    """The sign-in variables the secrets file or the environment sets."""
    return [key for key in KEYS if str(environment.get(key) or "").strip().strip("'\"").strip()]


def old_names(environment: Mapping[str, Any]) -> List[str]:
    """The beta names the secrets file still sets, which nothing reads."""
    return [key for key in RENAMED if str(environment.get(key) or "").strip().strip("'\"").strip()]


def _rename(block: str) -> str:
    """``block`` with the beta names spelled as the release names, keys and references alike."""
    for old, new in RENAMED.items():
        block = re.sub(rf"\b{old}\b", new, block)
    return block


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


def _add_variables(block: str) -> str:
    beside = None
    for beside in _BESIDE.finditer(block):
        pass
    if beside is None:
        return block
    indent, dash = beside.group(1), beside.group(2)
    lines = [
        f"{indent}{dash}{key}=${{{key}:-}}" if dash else f"{indent}{key}: ${{{key}:-}}"
        for key in KEYS
        if not re.search(rf"""(?m)^[ \t]+(?:-[ \t]*)?["']?{key}["']?[ \t]*[:=]""", block)
    ]
    return block[:beside.end()] + "".join("\n" + line for line in lines) + block[beside.end():]


def _add_mount(block: str, source: str, target: str) -> str:
    """``block`` with the key file mounted: the scaffold's commented line, or a new last entry."""
    entry = f"- ./{source}:{target}:ro"
    if re.search(rf"(?m)^[ \t]+-[^\n]*:{re.escape(target)}(?::|[\"']?[ \t]*$)", block):
        return block
    if re.search(rf"(?m)^[ \t]+target:[ \t]*[\"']?{re.escape(target)}[\"']?[ \t]*$", block):
        return block
    volumes = _VOLUMES.search(block)
    if volumes is None or not (volumes.group(2) or _BESIDE.search(block)):
        # An override that only adds mounts inherits the one in the base file.
        return block
    commented = re.compile(rf"(?m)^([ \t]+)#[ \t]*{re.escape(entry)}[ \t]*$")
    if commented.search(block):
        return commented.sub(lambda match: match.group(1) + entry, block, count=1)
    outer, position, end, indent = len(volumes.group(1)), volumes.end() + 1, None, ""
    for line in block[position:].splitlines(keepends=True):
        text = line.strip()
        depth = len(line) - len(line.lstrip())
        if text and not text.startswith("#"):
            if depth < outer or (depth == outer and not text.startswith("- ")):
                break
            if text.startswith("- ") and not indent:
                indent = line[:depth]
            end = position + len(line)
        position += len(line)
    if end is None or not indent:
        return block
    head = block[:end]
    return head + ("" if head.endswith("\n") else "\n") + f"{indent}{entry}\n" + block[end:]


def _apply(contents: str, source: str = "", target: str = "") -> Tuple[str, List[str]]:
    """``(contents, services)`` with the variables, and the key's mount when ``source`` is given. Idempotent."""
    present = _services(contents)
    spans = sorted((span, name) for name in READERS if name in present and (span := _span(contents, name)) is not None)
    changed: List[str] = []
    for (start, end), name in reversed(spans):
        block = contents[start:end]
        updated = _add_variables(_rename(block))
        if source:
            updated = _add_mount(updated, source, target)
        if updated != block:
            contents = contents[:start] + updated + contents[end:]
            changed.insert(0, name)
    return contents, changed


def _plan(root: Path, compose_files: Sequence[str], environment: Mapping[str, Any], strict: bool):
    updates: Dict[Path, str] = {}
    services: List[str] = []
    if not in_use(environment) and not old_names(environment):
        return updates, services
    target = key_path(environment)
    source = host_file(target)
    if source and not (root / source).is_file():
        source = ""
    for value in compose_files:
        try:
            path = _project_file(root, value)
        except StackCleanupError:
            if strict:
                raise
            continue
        original = path.read_text(encoding="utf-8")
        candidate, changed = _apply(original, source, target)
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


def migrate(project_root, compose_files: Sequence[str], environment: Mapping[str, Any]) -> Dict[str, Any]:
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
    ensure_writable(root, updates)
    archive = _archive_root(root)
    write_updates(root, updates, archive / "signin-env")
    result["backup_root"] = str(archive)
    result["applied"] = True
    return result
