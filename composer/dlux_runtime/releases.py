"""Release folders on the volume: stage one, verify it before activation, quarantine one that failed and keep its record."""

from __future__ import annotations

import json
import os
import re
import stat
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

from .. import request_files, safe_files
from ..app_permissions import SHARED_FILE_MODE
from ..versions import try_parse
from ..volume_files import clear, move_folder, opened_folder, replace_file
from .layout import _VERSION_DIR_RE, DluxRuntimeError, normalize_version, version_sort_key

QUARANTINE_REASON_FILENAME = "quarantine-reason.txt"
#: Names in ``releases/`` that are no versions: a release on its way in, and the copy it replaces.
INCOMING, REPLACED = ".incoming-", ".replaced-"


class ReleasesMixin:
    """Stages, verifies and quarantines releases."""

    # -- staging --------------------------------------------------------

    @staticmethod
    def bring_back(releases: int) -> None:
        """Give a release its name again when Composer was stopped between putting it aside and the new copy."""
        names = set(os.listdir(releases))
        for name in sorted(names):
            earlier = re.fullmatch(rf"{re.escape(REPLACED)}(.+)-[0-9a-f]{{32}}", name)
            if earlier and earlier[1] not in names and _VERSION_DIR_RE.fullmatch(earlier[1]):
                os.rename(name, earlier[1], src_dir_fd=releases, dst_dir_fd=releases)
                names.add(earlier[1])

    def stage_release(self, version, source_dir, *, overwrite=False) -> Path:
        """Move an unpacked release into ``releases/<version>/``.

        Staging is deliberately separate from activation: a release is put in
        place and verified *before* anything points at it, so a failure here
        never affects the running deployment.

        A source on another filesystem is copied, which can fail half way. The
        copy gets a name in ``releases/`` that is no version, and is renamed when
        it is whole: a rollback takes whatever version it finds there. An earlier
        copy of the same version goes only after that.
        """
        version = normalize_version(version)
        source = Path(source_dir)
        if not (source / "dlux").is_dir():
            raise DluxRuntimeError("Staged directory does not contain a 'dlux' package.")
        target = self.release_path(version)
        with self.releases_folder() as releases:
            if os.path.lexists(target) and not overwrite:
                return target
            self.bring_back(releases)
            clear(releases, INCOMING)
            incoming, replaced = f"{INCOMING}{uuid.uuid4().hex}", f"{REPLACED}{version}-{uuid.uuid4().hex}"
            here = {"src_dir_fd": releases, "dst_dir_fd": releases}
            try:
                move_folder(source, incoming, folder=releases)
                try:
                    os.rename(version, replaced, **here)
                except FileNotFoundError:
                    replaced = ""
                try:
                    os.rename(incoming, version, **here)
                except OSError:
                    if replaced:
                        os.rename(replaced, version, **here)
                    raise
                clear(releases, REPLACED)
            finally:
                clear(releases, INCOMING)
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
            manifest = json.loads(safe_files.read_bounded(manifest_path))
        except (OSError, ValueError, RecursionError) as exc:
            raise DluxRuntimeError(f"Release {version} has no readable release manifest.") from exc
        if not isinstance(manifest, dict):
            raise DluxRuntimeError(f"Release {version} has no readable release manifest.")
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
        target = request_files.volume_folder(self.failed) / version
        self.set_aside_quarantine(version)
        with self.releases_folder() as releases, opened_folder(self.failed) as failed:
            if stat.S_ISLNK(os.stat(version, dir_fd=releases, follow_symlinks=False).st_mode):
                os.unlink(version, dir_fd=releases)
                os.mkdir(version, dir_fd=failed)
            else:
                move_folder(version, version, source_folder=releases, folder=failed)
            if reason:
                with opened_folder(version, failed) as record:
                    replace_file(record, QUARANTINE_REASON_FILENAME, f"{reason.strip()}\n".encode("utf-8", "replace"),
                                 mode=SHARED_FILE_MODE)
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
            return safe_files.read_bounded(record / QUARANTINE_REASON_FILENAME).decode("utf-8", "replace").strip()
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
        name = normalize_version(version)
        if self.failed.is_symlink() or not self.failed.is_dir():
            return None
        with opened_folder(self.failed) as failed:
            names = set(os.listdir(failed))
            if name not in names:
                return None
            stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
            kept = f"{name}.{label}-{stamp}"
            suffix = 1
            while kept in names:
                suffix += 1
                kept = f"{name}.{label}-{stamp}-{suffix}"
            os.rename(name, kept, src_dir_fd=failed, dst_dir_fd=failed)
        return self.failed / kept
