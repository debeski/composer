"""The active pointer and the generation counter: read them, write them atomically, move the pointer to a release and back."""

from __future__ import annotations

import json
import os
import tempfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

from .. import safe_files
from ..app_permissions import SHARED_FILE_MODE
from .layout import DluxRuntimeError, normalize_version

VALID_SOURCES = frozenset({"image", "volume"})

#: What an operator runs to recover from an unusable ``active.json``.
POINTER_RECOVERY_HINT = (
    "Run './start.sh dlux rollback' to set it aside and return to the DjangoLux "
    "release baked into the image."
)


class UnusablePointer(DluxRuntimeError):
    """``state/active.json`` exists but cannot be used; ``set_aside_pointer`` recovers."""

    def __init__(self, problem: str):
        self.problem = problem
        super().__init__(f"{problem} {POINTER_RECOVERY_HINT}")


def _atomic_write(path: Path, text: str) -> None:
    """Write via a temp file in the same directory, then rename.

    The supervisor may read these files at any moment, including while a swap is
    in flight. A partial ``active.json`` would send the next container start to a
    release that does not exist.
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    handle, tmp_name = tempfile.mkstemp(dir=str(path.parent), prefix=f".{path.name}.", suffix=".tmp")
    tmp = Path(tmp_name)
    try:
        os.fchmod(handle, SHARED_FILE_MODE)
        with os.fdopen(handle, "w", encoding="utf-8") as stream:
            stream.write(text)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(tmp, path)
    finally:
        if tmp.exists():
            tmp.unlink(missing_ok=True)


class ActivationMixin:
    """Reads and moves state/active.json and state/generation."""

    # -- generation -----------------------------------------------------

    def read_generation(self) -> int:
        try:
            return max(0, int(safe_files.read_bounded(self.generation_file, 64).decode("ascii").strip()))
        except (OSError, ValueError):
            return 0

    def bump_generation(self) -> int:
        generation = self.read_generation() + 1
        _atomic_write(self.generation_file, f"{generation}\n")
        return generation

    # -- active pointer -------------------------------------------------

    def read_active(self) -> dict:
        """Current activation, or ``{}`` when the image release is in force.

        Never raises for a *missing* file — an unmanaged volume legitimately has
        none. It does raise for a file that exists but is unusable, because
        silently treating that as "no release" would mask a broken swap.
        """
        if not (self.active_file.exists() or self.active_file.is_symlink()):
            return {}
        try:
            payload = json.loads(safe_files.read_bounded(self.active_file).decode("utf-8"))
        except (OSError, ValueError, RecursionError) as exc:
            raise UnusablePointer("state/active.json is unreadable or not JSON.") from exc
        if not isinstance(payload, dict):
            raise UnusablePointer("state/active.json is not a JSON object.")
        source = payload.get("source")
        if source not in VALID_SOURCES:
            raise UnusablePointer(f"state/active.json has an invalid source: {str(source)[:40]!r}.")
        try:
            version = normalize_version(payload.get("version"))
        except DluxRuntimeError as exc:
            raise UnusablePointer(f"state/active.json names {exc}.") from exc
        result = {
            "version": version,
            "source": source,
            "path": str(payload.get("path") or ""),
            "generation": int(payload.get("generation") or self.read_generation()),
        }
        if source == "volume":
            release = self.release_path(version).resolve()
            try:
                release.relative_to(self.releases.resolve())
            except ValueError as exc:
                raise DluxRuntimeError("active.json points outside releases/.") from exc
            if not release.is_dir():
                raise UnusablePointer(f"state/active.json points at a missing release: {version}.")
            result["path"] = str(release)
        return result

    def set_aside_pointer(self) -> Optional[Path]:
        """Move an unusable ``active.json`` aside, keep it, and restart on the image.

        The file is renamed (never deleted) to ``active.json.unusable-<UTC time>``
        and the generation bumped, so every supervisor serves the baked package.
        DjangoLux reads a missing pointer under a new generation as a return to the
        image: it records the baked release and writes no pointer back.
        """
        if not (self.active_file.exists() or self.active_file.is_symlink()):
            return None
        stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
        target = self.state_dir / f"{self.active_file.name}.unusable-{stamp}"
        suffix = 1
        while target.exists() or target.is_symlink():
            suffix += 1
            target = self.state_dir / f"{self.active_file.name}.unusable-{stamp}-{suffix}"
        os.replace(self.active_file, target)
        self.bump_generation()
        return target

    def write_active(self, version, *, source="volume", generation=None) -> dict:
        version = normalize_version(version)
        if source not in VALID_SOURCES:
            raise DluxRuntimeError(f"Invalid runtime source: {source!r}")
        path = ""
        if source == "volume":
            release = self.release_path(version)
            if not release.is_dir():
                raise DluxRuntimeError(f"Release {version} is not staged; refusing to activate it.")
            path = str(release)
        payload = {
            "version": version,
            "source": source,
            "path": path,
            "generation": self.read_generation() if generation is None else int(generation),
        }
        _atomic_write(self.active_file, json.dumps(payload, sort_keys=True) + "\n")
        return payload

    # -- the swap -------------------------------------------------------

    def activate(self, version) -> dict:
        """Verify, then point the runtime at ``version`` and bump the generation.

        Returns the previous activation so a caller can roll back to it.
        """
        self.verify_release(version)
        previous = self.read_active()
        generation = self.bump_generation()
        self.write_active(version, source="volume", generation=generation)
        return previous

    def restore(self, previous: dict) -> dict:
        """Undo an activation, given the dict ``activate()`` returned.

        An empty dict means "there was no volume release" — the image copy was in
        force — so the pointer is removed rather than rewritten.
        """
        generation = self.bump_generation()
        if not previous:
            if self.active_file.exists():
                self.active_file.unlink()
            return {}
        return self.write_active(
            previous["version"],
            source=previous.get("source") or "volume",
            generation=generation,
        )
