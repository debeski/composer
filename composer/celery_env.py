"""Drop the ``CELERY_*`` lines a stack keeps once no service runs Celery.

DjangoLux scaffolds before 1.16 passed ``CELERY_BROKER_URL: "redis://redis:6379/2"``
and ``CELERY_RESULT_BACKEND: "redis://redis:6379/3"`` in the shared
``x-environment`` block, and their ``settings.py`` read both with
``os.getenv(<key>, <that same value>)``. A stack walked to schema 5 runs
DjangoLux's tasks in ``worker``; once its ``celery`` service is gone too, nothing
consumes these keys, and DjangoLux's doctor still counts ``CELERY_BROKER_URL`` as a
tie to Celery (``tasks.celery_deprecated``).

A key is a leftover while no service in the Compose files runs Celery (a service
named ``celery``/``celery-beat``/``beat``, or one whose ``command`` or ``entrypoint``
names it). A leftover is removable when dropping it cannot change what the app
sees: the key and its value are the old scaffold's, so a settings file that still
reads it gets the same default, and the block that holds it is merged by no
service but the scaffold's (``web``, ``worker``, ``smtp-relay``), so ``db`` is not
recreated for it. Every other leftover is held for the operator.

``inspect`` reads the Compose files only; ``preview`` and ``migrate`` drop the
removable lines (``migrate`` only when nothing else differs in the resolved stack),
archive the original under
``.xclude/composer-check/<UTC>/celery-env/`` and recreate nothing themselves.
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple

from . import compose_edit
from .safe_files import read_stack_text
from .stack_cleanup import StackCleanupError, _project_file
from .stack_schema import preview_diff
from .update_policy_env import SCAFFOLD_MERGERS, _block_span, _merges
from .worker_migration import _services

SHARED_BLOCK = "x-environment"
SCAFFOLD_VALUES = {
    "CELERY_BROKER_URL": "redis://redis:6379/2",
    "CELERY_RESULT_BACKEND": "redis://redis:6379/3",
}
CELERY_SERVICES = frozenset(("celery", "celery-beat", "celery_beat", "beat"))
_LINE = re.compile(
    r"""(?m)^[ \t]+(?:-[ \t]+)?["']?(CELERY_[A-Z0-9_]+)["']?[ \t]*[:=][ \t]*([^\n#]*?)[ \t]*(?:#[^\n]*)?(?:\n|\Z)"""
)
_TOP_BLOCK = re.compile(r"(?m)^(x-[A-Za-z0-9_.-]+):[^\n]*\n")
_RUNS = re.compile(r"(?ms)^    (?:command|entrypoint):(.*?)(?=^    \S|^  \S|\Z)")
_ANCHOR = re.compile(r"&([A-Za-z0-9_.-]+)")


def _strip_comments(text: str) -> str:
    return re.sub(r"(?m)(^|[ \t])#[^\n]*", r"\1", text)


def runs_celery(texts: Sequence[str]) -> bool:
    """Does any service in ``texts`` run Celery (by name, command or entrypoint)?"""
    for text in texts:
        for name in _services(text):
            if name in CELERY_SERVICES:
                return True
            span = _block_span(text, name)
            if span and any("celery" in run.lower() for run in _RUNS.findall(_strip_comments(text[span[0]:span[1]]))):
                return True
    return False


def _owners(text: str) -> List[Tuple[int, int, str]]:
    spans = [(span[0], span[1], name) for name in _services(text) if (span := _block_span(text, name))]
    for header in _TOP_BLOCK.finditer(text):
        end = re.compile(r"(?m)^\S").search(text, header.end())
        spans.append((header.start(), end.start() if end else len(text), header.group(1)))
    return sorted(spans)


def _block_mergers(texts: Sequence[str], block: str, text: str) -> set:
    """The services that merge the top-level ``block`` of ``text`` (by its anchor), across ``texts``."""
    header = re.search(rf"(?m)^{re.escape(block)}:([^\n]*)\n", text)
    if not header:
        return set()
    anchor = _ANCHOR.search(header.group(1)) or re.match(r"(?:[ \t]*(?:#[^\n]*)?\n)*[ \t]+&([A-Za-z0-9_.-]+)[ \t]*$",
                                                          text[header.end():], re.MULTILINE)
    if not anchor:
        return set()
    return {
        name for other in texts for name in _services(other)
        if (span := _block_span(other, name)) and _merges(other[span[0]:span[1]], anchor.group(1))
    }


def leftovers(texts: Sequence[str]) -> List[List[Dict[str, Any]]]:
    """Per text: each ``CELERY_*`` line as ``{key, owner, start, end, removable, reason}``; empty while Celery runs."""
    if runs_celery(texts):
        return [[] for _text in texts]
    found: List[List[Dict[str, Any]]] = []
    for text in texts:
        owners = _owners(text)
        entries = []
        for match in _LINE.finditer(text):
            owner = next((name for start, end, name in owners if start <= match.start() < end), None)
            if owner is None:
                continue
            key, value = match.group(1), match.group(2).strip().strip("\"'")
            reason = ""
            if SCAFFOLD_VALUES.get(key) != value:
                reason = "value"
            elif owner.startswith("x-") and not _block_mergers(texts, owner, text) <= SCAFFOLD_MERGERS:
                reason = "shared"
            entries.append({"key": key, "owner": owner, "start": match.start(), "end": match.end(),
                            "removable": not reason, "reason": reason})
        found.append(entries)
    return found


def transform(texts: Sequence[str]) -> List[str]:
    """``texts`` without their removable ``CELERY_*`` lines. Idempotent."""
    result = []
    for text, entries in zip(texts, leftovers(texts)):
        for entry in sorted((e for e in entries if e["removable"]), key=lambda e: e["start"], reverse=True):
            text = text[:entry["start"]] + text[entry["end"]:]
        result.append(text)
    return result


def _read(project_root: Path, compose_files: Sequence[str], strict: bool) -> Dict[Path, str]:
    texts: Dict[Path, str] = {}
    for value in compose_files:
        try:
            path = _project_file(project_root, value)
        except StackCleanupError:
            if strict:
                raise
            continue
        texts[path] = read_stack_text(path)
    return texts


def _plan(project_root: Path, compose_files: Sequence[str], strict: bool = True) -> Dict[Path, str]:
    texts = _read(project_root, compose_files, strict)
    return {
        path: candidate for (path, original), candidate in zip(texts.items(), transform(list(texts.values())))
        if candidate != original
    }


def inspect(project_root, compose_files: Sequence[str]) -> Dict[str, Any]:
    """``{"files", "services", "removable", "held"}``; each entry of the last two is ``(file, owner, key[, reason])``."""
    root = Path(project_root).resolve()
    texts = _read(root, compose_files, strict=False)
    removable: List[Tuple[str, str, str]] = []
    held: List[Tuple[str, str, str, str]] = []
    for path, entries in zip(texts, leftovers(list(texts.values()))):
        name = str(path.relative_to(root))
        for entry in entries:
            if entry["removable"]:
                removable.append((name, entry["owner"], entry["key"]))
            else:
                held.append((name, entry["owner"], entry["key"], entry["reason"]))
    services: List[str] = []
    for _name, owner, _key in removable:
        if owner not in services:
            services.append(owner)
    return {
        "files": sorted(dict.fromkeys(name for name, _owner, _key in removable)),
        "services": services,
        "removable": removable,
        "held": held,
    }


def preview(project_root, compose_files: Sequence[str]) -> Dict[str, Any]:
    root = Path(project_root).resolve()
    updates = _plan(root, compose_files, strict=False)
    return {
        "files": sorted(str(path.relative_to(root)) for path in updates),
        "diff": preview_diff(root, updates) if updates else "",
    }


def migrate(
    project_root, compose_files: Sequence[str], *, environment: Optional[Mapping[str, str]] = None, command_runner=None,
) -> Dict[str, Any]:
    root = Path(project_root).resolve()
    updates = _plan(root, compose_files)
    result: Dict[str, Any] = {
        "applied": False,
        "files": sorted(str(path.relative_to(root)) for path in updates),
        "backup_root": "",
    }
    if not updates:
        return result
    result["backup_root"] = compose_edit.guarded_write(
        root, compose_files, updates, "celery-env", compose_edit.variables_only(SCAFFOLD_VALUES),
        environment=environment, command_runner=command_runner,
    )
    result["applied"] = True
    return result
