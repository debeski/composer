"""Release folders on the volume: stage one, verify it before activation, quarantine one that failed and keep its record."""

from __future__ import annotations

import json
import os
import shutil
import tempfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

from .. import request_files
from ..versions import try_parse
from .activation import _atomic_write
from .layout import _VERSION_DIR_RE, DluxRuntimeError, normalize_version, version_sort_key

QUARANTINE_REASON_FILENAME = "quarantine-reason.txt"
#: A release on its way into ``releases/``, under ``staging/``.
INCOMING_PREFIX = "incoming-"


class ReleasesMixin:
    """Stages, verifies and quarantines releases."""

    # -- staging --------------------------------------------------------

    def staging_folder(self) -> Path:
        """``staging/`` as a folder of this volume; a link or a file at its name is set aside, never followed."""
        if self.staging.is_symlink() or (self.staging.exists() and not self.staging.is_dir()):
            request_files.refuse(self.staging, "it is not a folder")
        self.staging.mkdir(parents=True, exist_ok=True)
        return self.staging

    def stage_release(self, version, source_dir, *, overwrite=False) -> Path:
        """Move an unpacked release into ``releases/<version>/``.

        Staging is deliberately separate from activation: a release is put in
        place and verified *before* anything points at it, so a failure here
        never affects the running deployment.

        A source on another filesystem is copied, which can fail half way. The
        copy is made under ``staging/`` and renamed into place when it is whole:
        a rollback takes whatever it finds in ``releases/``.
        """
        version = normalize_version(version)
        source = Path(source_dir)
        if not (source / "dlux").is_dir():
            raise DluxRuntimeError("Staged directory does not contain a 'dlux' package.")
        target = self.release_path(version)
        if target.exists() and not overwrite:
            return target
        staging = self.staging_folder()
        for entry in os.scandir(staging):  # A killed run's copy.
            if entry.name.startswith(INCOMING_PREFIX) and entry.is_dir(follow_symlinks=False):
                shutil.rmtree(entry.path, ignore_errors=True)
        holder = Path(tempfile.mkdtemp(prefix=INCOMING_PREFIX, dir=staging))
        incoming = holder / version
        try:
            shutil.move(str(source), str(incoming))
            if target.exists():
                shutil.rmtree(target)
            target.parent.mkdir(parents=True, exist_ok=True)
            os.rename(incoming, target)
        finally:
            shutil.rmtree(holder, ignore_errors=True)
        return target

    def verify_release(self, version) -> dict:
        """Check a staged release before it is allowed to become active.

        Reads the release manifest the wheel carries and confirms it describes
        the version the directory claims. A mismatch means the artifact is not
        what was asked for, which must fail *before* activation, not after a
        restart.
        """
        version = normalize_version(version)
        release = self.release_path(version)
        if not release.is_dir():
            raise DluxRuntimeError(f"Release {version} is not staged.")
        manifest_path = release / "dlux" / "release-manifest.json"
        try:
            manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            raise DluxRuntimeError(f"Release {version} has no readable release manifest.") from exc
        declared = str(manifest.get("version") or "").strip()
        if declared != version:
            raise DluxRuntimeError(
                f"Release directory {version} contains DjangoLux {declared or 'unknown'}."
            )
        # Inline safety is schema-dependent: schema 1 declares `inline_safe`
        # outright, schema 2 derives it from install/migrations and never carries
        # the key. Reading it directly refused every schema-2 release here, after
        # the wheel had already been fetched, verified and staged. Defer to the
        # one normalizer both halves of the update path already use.
        from ..dlux_release_source import ReleaseSourceError, normalize_manifest

        try:
            normalized = normalize_manifest(manifest, version)
        except ReleaseSourceError as exc:
            raise DluxRuntimeError(str(exc)) from exc
        if not normalized.get("inline_safe"):
            raise DluxRuntimeError(
                normalized.get("stack_schema_reason")
                or f"Release {version} may not be applied inline; refusing to activate it."
            )
        return normalized

    def quarantine(self, version, reason="") -> Optional[Path]:
        """Move a release out of ``releases/`` so it cannot be activated again.

        An earlier record of the same version (a retry that failed again) is set
        aside for audit, never deleted.
        """
        version = normalize_version(version)
        release = self.release_path(version)
        if not release.is_dir():
            return None
        self.failed.mkdir(parents=True, exist_ok=True)
        target = self.failed / version
        self.set_aside_quarantine(version)
        shutil.move(str(release), str(target))
        if reason:
            _atomic_write(target / QUARANTINE_REASON_FILENAME, reason.strip() + "\n")
        return target

    def quarantined_reason(self, version) -> Optional[str]:
        """Why ``version`` sits quarantined under ``failed/``; None when it does not.

        ``''`` is a quarantine without a recorded reason. DjangoLux archives its
        own leftovers in ``failed/`` too, under names that are not versions.
        """
        try:
            record = self.failed / normalize_version(version)
        except DluxRuntimeError:
            return None
        if not record.is_dir():
            return None
        try:
            return (record / QUARANTINE_REASON_FILENAME).read_text(
                encoding="utf-8", errors="replace"
            ).strip()
        except OSError:
            return ""

    def quarantined_versions(self) -> list:
        """Releases quarantined after a failed update, oldest first."""
        if not self.failed.is_dir():
            return []
        found = [
            entry.name for entry in self.failed.iterdir()
            if entry.is_dir() and _VERSION_DIR_RE.fullmatch(entry.name)
            and try_parse(entry.name) is not None
        ]
        return sorted(found, key=version_sort_key)

    def set_aside_quarantine(self, version, label="retried") -> Optional[Path]:
        """Move ``failed/<version>`` to ``failed/<version>.<label>-<UTC time>``.

        That name is not a version, so the release stops counting as
        quarantined while its record stays on the volume.
        """
        record = self.failed / normalize_version(version)
        if not (record.exists() or record.is_symlink()):
            return None
        stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
        target = self.failed / f"{record.name}.{label}-{stamp}"
        suffix = 1
        while target.exists() or target.is_symlink():
            suffix += 1
            target = self.failed / f"{record.name}.{label}-{stamp}-{suffix}"
        record.rename(target)
        return target
