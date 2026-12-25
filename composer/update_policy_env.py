"""Pass ``DLUX_UPDATE_POLICY`` to web, the worker and the resident pair.

DjangoLux's scaffold carries the line in the shared ``x-environment`` block, which
only ``web``, ``worker`` and ``smtp-relay`` merge, and in each resident service.
The repair writes the same shape when the block is merged the scaffold's way. Older
stacks also merge that block into ``db`` and other services that never read the
policy; there the block is left alone and the line goes into the ``environment:``
of each reader that does not receive it yet, so only that reader is recreated::

  web:
    environment:
      <<: *de
      DLUX_UPDATE_POLICY: "${DLUX_UPDATE_POLICY:-all}"

The readers are ``web``, ``worker`` (``celery`` on a stack with no ``worker``),
``composer-agent`` and ``composer-executor``. A reader passes the policy when its
own block names it or merges an ``x-`` block that does, so a stack that already
carries it in ``x-environment`` is left as it is. ``preview`` and ``migrate`` name
the services they change; ``migrate`` writes nothing when anything but the policy would
differ in the resolved stack. They archive the original under
``.xclude/composer-check/<UTC>/update-policy/`` and recreate nothing: the next
``./start.sh`` recreates what changed. A reader with no ``environment:`` key to
add the line to is left alone with a note to add it by hand.
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any, Dict, Iterable, List, Mapping, Optional, Sequence, Tuple

from . import compose_edit, update_policy
from .safe_files import read_stack_text
from .stack_cleanup import _project_file
from .stack_lifecycle import join
from .stack_schema import preview_diff

KEY = update_policy.ENV_KEY
VALUE = "${DLUX_UPDATE_POLICY:-all}"
SHARED = ("web", "worker")
RESIDENTS = ("composer-executor", "composer-agent")
READERS = SHARED + RESIDENTS
_ORDER = ("web", "worker", "celery", "composer-agent", "composer-executor")
_RESIDENT_ANCHORS = ("COMPOSER_REGISTRY_HOST", "WEB_IMAGE")
_SERVICE_NAMES = re.compile(r"(?m)^  ([A-Za-z0-9_.-]+):[ \t]*$")
_ENV_HEADER = re.compile(r"(?m)^    environment:[ \t]*([^\n]*)\n")
# A list may stand at its key's own indentation.
_ENV_END = re.compile(r"(?m)^(?!      |    - |[ \t]*(?:#.*)?$)")
_ALIAS = re.compile(r"\*([A-Za-z0-9_.-]+)")
_SHARED_BLOCK = "x-environment"
_SHARED_ANCHORS = ("DLUX_INLINE_UPDATES_ENABLED", "DLUX_UPDATE_RUNTIME_ROOT", "DLUX_UPDATE_CHECK_INTERVAL")
SCAFFOLD_MERGERS = frozenset(("web", "worker", "celery", "smtp-relay"))


def readers(services: Iterable[str]) -> List[str]:
    """The services among ``services`` that read the policy: celery stands in for a missing worker."""
    present = set(services or ())
    wanted = set(READERS) | ({"celery"} if "worker" not in present else set())
    return [name for name in _ORDER if name in present and name in wanted]


def _environment(service: Any) -> Dict[str, Any]:
    environment = (service or {}).get("environment") if isinstance(service, dict) else None
    if isinstance(environment, list):
        return dict(str(item).split("=", 1) if "=" in str(item) else (str(item), "") for item in environment)
    return environment if isinstance(environment, dict) else {}


def missing_services(model: Mapping[str, Any]) -> List[str]:
    """The readers the resolved Compose model defines but does not pass the policy to."""
    services = model.get("services") if isinstance(model.get("services"), dict) else {}
    return [name for name in readers(services) if KEY not in _environment(services[name])]


def _services_section(contents: str) -> str:
    match = re.search(r"(?ms)^services:[ \t]*\n(.*?)(?=^\S|\Z)", contents)
    return match.group(1) if match else ""


def _anchors(contents: str) -> Dict[str, bool]:
    """``{anchor: passes the policy}`` for each top-level ``x-`` block."""
    found: Dict[str, bool] = {}
    for header in re.finditer(r"(?m)^x-[A-Za-z0-9_.-]+:([^\n]*)\n", contents):
        end = re.compile(r"(?m)^\S").search(contents, header.end())
        body = contents[header.end():end.start() if end else len(contents)]
        name = re.search(r"&([A-Za-z0-9_.-]+)", header.group(1)) or re.search(
            r"(?m)^[ \t]+&([A-Za-z0-9_.-]+)[ \t]*$", body)
        if name:
            found[name.group(1)] = bool(re.search(rf"(?m)^[ \t]+{KEY}:", body))
    return found


def _block_span(contents: str, service: str) -> Optional[Tuple[int, int]]:
    section = re.search(r"(?ms)^services:[ \t]*\n(.*?)(?=^\S|\Z)", contents)
    if not section:
        return None
    header = re.compile(rf"(?m)^  {re.escape(service)}:[ \t]*$").search(contents, section.start(1), section.end(1))
    if not header:
        return None
    following = _SERVICE_NAMES.search(contents, header.end(), section.end(1))
    return header.start(), following.start() if following else section.end(1)


def _environment_span(block: str) -> Optional[Tuple[re.Match, int]]:
    header = _ENV_HEADER.search(block)
    if not header:
        return None
    end = _ENV_END.search(block, header.end())
    return header, end.start() if end else len(block)


def _passes(block: str, anchors: Mapping[str, bool]) -> bool:
    span = _environment_span(block)
    if not span:
        return False
    header, end = span
    inline = header.group(1).split("#", 1)[0].strip()
    if inline:
        return bool(re.search(rf"\b{KEY}\b", inline)) or any(
            anchors.get(alias) for alias in _ALIAS.findall(inline))
    body = block[header.end():end]
    if re.search(rf"""(?m)^[ \t]+(?:{KEY}:|-[ \t]*["']?{KEY}(?:=|["']?[ \t]*$))""", body):
        return True
    return any(anchors.get(alias) for merge in re.findall(r"(?m)^[ \t]+<<:([^\n]*)", body)
               for alias in _ALIAS.findall(merge))


def _merges(block: str, anchor: str) -> bool:
    """Does the service ``block``'s ``environment:`` merge the ``x-`` block named ``anchor``?"""
    span = _environment_span(block)
    if not span:
        return False
    header, end = span
    inline = header.group(1).split("#", 1)[0].strip()
    merges = [inline] if inline else re.findall(r"(?m)^[ \t]+<<:([^\n]*)", block[header.end():end])
    return any(anchor in _ALIAS.findall(merge) for merge in merges)


def _shared_anchor(text: str) -> Optional[str]:
    """The anchor of ``x-environment``, on its header line or the first line of its body."""
    header = re.search(rf"(?m)^{_SHARED_BLOCK}:[ \t]*(?:&([A-Za-z0-9_.-]+))?[^\n]*\n", text)
    if not header:
        return None
    if header.group(1):
        return header.group(1)
    body = re.search(r"(?m)^(?:[ \t]+(?:#[^\n]*)?\n)*[ \t]+&([A-Za-z0-9_.-]+)[ \t]*$", text[header.end():])
    return body.group(1) if body and body.start() == 0 else None


def _add_shared(text: str) -> str:
    """``text`` with the policy line in its ``x-environment`` block (after the scaffold's neighbours)."""
    header = re.search(rf"(?m)^{_SHARED_BLOCK}:[^\n]*\n", text)
    end = re.compile(r"(?m)^\S").search(text, header.end())
    stop = end.start() if end else len(text)
    body = text[header.end():stop]
    first = re.search(r"(?m)^([ \t]+)\S", body)
    indent = first.group(1) if first else "  "
    line = f'{indent}{KEY}: "{VALUE}"\n'
    at = 0
    for anchor in _SHARED_ANCHORS:
        match = re.search(rf"(?m)^{indent}{anchor}:.*\n", body)
        if match:
            at = match.end()
            break
    return text[:header.end()] + body[:at] + line + body[at:] + text[stop:]


def _shared_like_scaffold(texts: Sequence[str], defined: Sequence[set], wanted: Sequence[str]) -> Optional[int]:
    """The index of the file whose ``x-environment`` can carry the policy as the scaffold's does, or None.

    Only when no service but the scaffold's (web, worker or celery, smtp-relay) merges it,
    a reader does, and the block does not already pass the policy."""
    for index, text in enumerate(texts):
        anchor = _shared_anchor(text)
        if not anchor or _anchors(text).get(anchor):
            continue
        mergers = {
            name for other, names in zip(texts, defined) for name in names
            if (span := _block_span(other, name)) and _merges(other[span[0]:span[1]], anchor)
        }
        if mergers and mergers <= SCAFFOLD_MERGERS and mergers & set(wanted):
            return index
    return None


def _add(block: str, service: str) -> Optional[str]:
    """``block`` with the policy line in its ``environment:``, or None when it has no plain one."""
    span = _environment_span(block)
    if not span:
        return None
    header, end = span
    inline = header.group(1).split("#", 1)[0].strip()
    if inline:
        if not re.fullmatch(r"\*[A-Za-z0-9_.-]+", inline):
            return None
        replaced = f'    environment:\n      <<: {inline}\n      {KEY}: "{VALUE}"\n'
        return block[:header.start()] + replaced + block[header.end():]
    body = block[header.end():end]
    first = re.search(r"(?m)^([ \t]+)([^\s#])", body)
    indent = first.group(1) if first else "      "
    if first and first.group(2) == "-":
        return block[:header.end()] + f'{indent}- "{KEY}={VALUE}"\n' + block[header.end():]
    line = f'{indent}{KEY}: "{VALUE}"\n'
    for anchor in (_RESIDENT_ANCHORS if service in RESIDENTS else ()) + ("<<",):
        match = re.search(rf"(?m)^{indent}{re.escape(anchor)}:.*\n", body)
        if match:
            at = header.end() + match.end()
            return block[:at] + line + block[at:]
    return block[:header.end()] + line + block[header.end():]


def _apply(texts: Sequence[str]) -> Tuple[List[str], List[str], List[str]]:
    """``(texts, services changed, readers left without the policy)`` across one stack's files."""
    defined = [set(_SERVICE_NAMES.findall(_services_section(text))) for text in texts]
    wanted = readers(set().union(*defined) if defined else set())
    given = set()
    for text, names in zip(texts, defined):
        anchors = _anchors(text)
        for name in wanted:
            span = _block_span(text, name) if name in names else None
            if span and _passes(text[span[0]:span[1]], anchors):
                given.add(name)
    updated, added = list(texts), []
    missing = [name for name in wanted if name not in given]
    shared = _shared_like_scaffold(updated, defined, missing) if missing else None
    if shared is not None:
        updated[shared] = _add_shared(updated[shared])
        anchor = _shared_anchor(updated[shared])
        for index, names in enumerate(defined):
            for name in sorted(names, key=lambda item: (_ORDER + ("smtp-relay",) + (item,)).index(item)):
                span = _block_span(updated[index], name)
                if span and _merges(updated[index][span[0]:span[1]], anchor) and name not in added:
                    given.add(name)
                    added.append(name)
    for name in (name for name in wanted if name not in given):
        for index, names in enumerate(defined):
            span = _block_span(updated[index], name) if name in names else None
            changed = _add(updated[index][span[0]:span[1]], name) if span else None
            if changed is not None:
                updated[index] = updated[index][:span[0]] + changed + updated[index][span[1]:]
                added.append(name)
                break
    left = [name for name in wanted if name not in given and name not in added]
    return updated, added, left


def transform(contents: str) -> str:
    """Add the policy line to each reader in one file that lacks it. Idempotent."""
    return _apply([contents])[0][0]


def _plan(project_root: Path, compose_files: Sequence[str]) -> Tuple[Dict[Path, str], List[str], List[str]]:
    paths = [_project_file(project_root, value) for value in compose_files]
    originals = [read_stack_text(path) for path in paths]
    candidates, added, left = _apply(originals)
    updates = {path: new for path, old, new in zip(paths, originals, candidates) if new != old}
    return updates, added, left


def _note(added: Sequence[str], left: Sequence[str]) -> str:
    parts = []
    if added:
        one = len(added) == 1
        parts.append(
            f"{join(added)} receive{'s' if one else ''} {KEY} from the secrets file; no other service "
            "changes. "
            f"Run './start.sh' afterwards to recreate {'it' if one else 'them'}."
        )
    if left:
        parts.append(f"{join(left)} {'has' if len(left) == 1 else 'have'} no environment key to add {KEY} to; "
                     "add it by hand.")
    return " ".join(parts)


def preview(project_root, compose_files: Sequence[str]) -> Dict[str, Any]:
    root = Path(project_root).resolve()
    updates, added, left = _plan(root, compose_files)
    return {
        "files": [str(path.relative_to(root)) for path in updates],
        "services": added,
        "diff": preview_diff(root, updates) if updates else "",
        "note": _note(added, left) if updates else "",
    }


def migrate(
    project_root, compose_files: Sequence[str], *, environment: Optional[Mapping[str, str]] = None, command_runner=None,
) -> Dict[str, Any]:
    root = Path(project_root).resolve()
    updates, added, _left = _plan(root, compose_files)
    result: Dict[str, Any] = {
        "applied": False,
        "files": [str(path.relative_to(root)) for path in updates],
        "services": added,
        "backup_root": "",
    }
    if not updates:
        return result
    result["backup_root"] = compose_edit.guarded_write(
        root, compose_files, updates, "update-policy", compose_edit.variables_only([KEY]),
        environment=environment, command_runner=command_runner,
    )
    result["applied"] = True
    return result
