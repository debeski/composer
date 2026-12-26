"""Which paths lie on a runtime volume, and how a child process learns of one."""

from __future__ import annotations

import os
from pathlib import Path
from typing import Dict, Optional, Tuple

from .refusals import PathLike

#: Where the generated stacks mount the volume; ``volume_root`` adds the others.
DEFAULT_ROOT = "/opt/dlux-runtime"
_ROOTS = {DEFAULT_ROOT}
#: An operator's own links to a state folder: such a path is followed once, at its start.
_LINKED: set = set()
#: State folders ``volume_of`` has judged: a link put there later changes nothing for this process.
_DECIDED: set = set()
#: The names a volume's folders have: at its root, in ``state/`` and in the agent's folder.
_FOLDERS = frozenset({"state", "releases", "staging", "downloads", "failed", "proxy", "agent", "relay", "requests", "results"})
#: How a child process learns of a state folder that is not at the default root (``for_children``).
STATE_VARIABLE = "COMPOSER_RUNTIME_STATE"
_OPERATORS_LINK = "link:"


def volume_root(path: PathLike) -> None:
    """``path`` is the root of a runtime volume: nothing is followed in the folders such a volume has."""
    _ROOTS.update({os.path.abspath(path), os.path.realpath(path)})


def volume_of(state: PathLike) -> None:
    """``state`` holds the requests: ``<root>/state`` in the generated stacks, else a folder an operator chose.

    A link that stands there already, on another path than the generated one, is that operator's own.
    """
    folder = Path(os.path.abspath(state))
    if str(folder) in _DECIDED:
        return
    _DECIDED.add(str(folder))
    if folder.name != "state" or folder.parent == folder.parent.parent:
        volume_root(folder)
    elif folder.is_symlink() and folder.is_dir() and str(folder.parent) != DEFAULT_ROOT:
        _LINKED.add(str(folder))
    else:
        volume_root(folder.parent)


def for_children(state: PathLike) -> Dict[str, str]:
    """The variable that tells a child process what ``volume_of`` decided here: a link may stand there by now."""
    folder = os.path.abspath(state)
    return {STATE_VARIABLE: f"{_OPERATORS_LINK if folder in _LINKED else ''}{folder}"}


def _told_by_parent(value: str) -> None:
    _DECIDED.add(value.removeprefix(_OPERATORS_LINK))
    if value.startswith(_OPERATORS_LINK):
        _LINKED.add(value[len(_OPERATORS_LINK):])
    elif value:
        folder = Path(value)
        volume_root(folder.parent if folder.name == "state" and folder.parent != folder.parent.parent else folder)


def _on_a_volume(path: PathLike) -> Optional[Tuple[str, Tuple[str, ...]]]:
    """``(root, names below it)`` of a path on a known volume, else None."""
    full = os.path.abspath(path)
    # The outermost root first: what lies below another one can be swapped itself.
    for root in (*_LINKED, *sorted(_ROOTS, key=len)):
        if full != root and not full.startswith(root.rstrip("/") + "/"):
            continue
        names = tuple(name for name in os.path.relpath(full, root).split("/") if name != ".")
        # Beside the volume's own folders an operator may keep others, linked or not.
        if root == DEFAULT_ROOT or not names or names[0] in _FOLDERS:
            return root, names
    return None


def is_on_a_volume(file: PathLike) -> bool:
    """Whether ``file`` lies in one of the volume's folders."""
    return _on_a_volume(Path(file).parent) is not None


_told_by_parent(os.environ.get(STATE_VARIABLE) or "")
