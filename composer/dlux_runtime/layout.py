"""The volume's folders, and how a release version becomes a folder name and is ordered."""

from __future__ import annotations

import os
import re
import uuid
from contextlib import contextmanager
from pathlib import Path
from typing import Iterator

from ..versions import try_parse
from ..volume_files import clear, folder_again, open_folder, reached, volume_root

CONTRACT_SCHEMA_VERSION = 1

# Mirrors dlux/updater/runtime.py::_VERSION_DIR_RE. A version becomes a
# directory name, so it is validated rather than trusted.
_VERSION_DIR_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._+-]{0,63}$")


def version_sort_key(version) -> tuple:
    """PEP 440 ordering for a release version, total over unparseable input.

    The tuple's first element separates "could not be parsed" from "parsed", so
    an unreadable directory name sorts below every real release instead of
    raising in the middle of a rollback.

    This used to split on punctuation and score every non-numeric part as -1,
    which collapsed ``1.9.0b1``, ``1.9.0b2`` and ``1.9.0`` onto one key. That is
    harmless while only stable releases are staged and wrong the moment a beta
    is: the rollback target search looks for a release *strictly below* the
    active one, and a tie is not below, so a rollback from 1.9.0 would step past
    its own beta to the image copy. The prune has the same tie.
    """
    parsed = try_parse(version)
    return (0,) if parsed is None else (1, parsed)


class DluxRuntimeError(RuntimeError):
    """The runtime volume is not in a state Composer can safely act on."""


def normalize_version(value) -> str:
    """Validate a version that is about to become a directory name.

    Two independent gates, both required: it must be a real PEP 440 version, and
    it must be safe as a path segment. The string is returned unchanged rather
    than canonicalised — the directory on the volume was created under the name
    the release carries, and rewriting ``1.9.0b1`` to some other spelling here
    would look for a path that does not exist.
    """
    raw = str(value or "").strip()
    if not raw or try_parse(raw) is None or not _VERSION_DIR_RE.fullmatch(raw):
        raise DluxRuntimeError(f"Invalid DjangoLux version: {raw!r}")
    return raw


def folders_again(root) -> None:
    """Make the folders beside ``state/`` and ``releases/`` folders again: DjangoLux offers no update while a file or a
    link to nowhere has one of their names, and Composer itself comes to them only later."""
    for name in ("staging", "downloads", "failed"):
        folder_again(Path(root) / name)


class LayoutMixin:
    """The volume's paths and the releases staged on it."""

    def __init__(self, root="/opt/dlux-runtime"):
        self.root = Path(root).expanduser().resolve()
        volume_root(self.root)
        self.releases = self.root / "releases"
        self.staging = self.root / "staging"
        self.downloads = self.root / "downloads"
        self.failed = self.root / "failed"
        self.state_dir = self.root / "state"
        self.active_file = self.state_dir / "active.json"
        self.generation_file = self.state_dir / "generation"

    # -- layout ---------------------------------------------------------

    def exists(self) -> bool:
        return self.root.is_dir()

    def release_path(self, version) -> Path:
        return self.releases / normalize_version(version)

    @contextmanager
    def releases_folder(self) -> Iterator[int]:
        """A descriptor of ``releases/``: what is removed or renamed by its name below it stays on the volume,
        whatever takes the folder's place meanwhile."""
        try:
            self.releases.mkdir(parents=True, exist_ok=True)
            opened = open_folder(self.releases)
        except OSError as exc:
            raise DluxRuntimeError(f"releases/ on the runtime volume cannot be used as a folder of its own: {exc}") from exc
        try:
            yield opened
        finally:
            os.close(opened)

    def new_staging_folder(self) -> Path:
        """A new name for a folder under ``staging/``; what killed runs left there is removed."""
        with reached(self.staging, write=True) as staging:
            clear(staging, "unpacked", "incoming")
        return self.staging / f"unpacked-{uuid.uuid4().hex}"

    def staged_versions(self) -> list:
        """Staged releases, oldest first — by version, not by string.

        `sorted()` alone puts "1.8.10" *below* "1.8.9", which is wrong the first
        time a two-digit patch is staged: the rollback would pick the wrong
        target and the prune would drop the wrong release.
        """
        if self.releases.is_symlink() or not self.releases.is_dir():
            return []
        found = []
        for entry in self.releases.iterdir():
            if entry.is_dir() and _VERSION_DIR_RE.fullmatch(entry.name):
                found.append(entry.name)
        return sorted(found, key=version_sort_key)
