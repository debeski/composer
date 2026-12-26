"""Composer's writer for the DjangoLux runtime volume.

The layout is a cross-repo contract with dlux/updater/runtime.py, so these tests
pin the shape as much as the behaviour.
"""

import contextlib
import errno
import json
import os
import shutil
import subprocess
import sys
import time
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, REPO_ROOT)

from composer.dlux_runtime import (
    DluxRuntime,
    DluxRuntimeError,
    PackageOperationBusy,
    UnusablePointer,
    normalize_version,
)


def _stage_source(root: Path, version: str, *, manifest_version=None, inline_safe=True) -> Path:
    """Build an unpacked release directory the way a wheel would unpack."""
    src = root / f"unpacked-{version}"
    (src / "dlux").mkdir(parents=True)
    manifest = {
        "schema_version": 1,
        "version": manifest_version or version,
        "inline_safe": inline_safe,
    }
    (src / "dlux" / "release-manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
    return src


def _schema_two_source(root: Path, version: str, *, effect="none", inline="allowed") -> Path:
    """A real DjangoLux 1.8.7-shaped manifest: no `inline_safe` key at all."""
    src = root / f"unpacked-{version}"
    (src / "dlux").mkdir(parents=True)
    manifest = {
        "schema_version": 2,
        "version": version,
        "requires": {"updater_schema": ">=1", "baked_image": ">=1.2.7"},
        "migrations": {"effect": effect, "rollback_compatible": True, "downtime": "none"},
        "install": {"inline": inline},
        "rollback": {"supported": True},
    }
    (src / "dlux" / "release-manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
    return src


def _another_filesystem():
    """``move_folder``'s own rename is refused, as between two filesystems."""
    rename = os.rename

    def refuse(source, target, **kwargs):
        if None in kwargs.values():
            raise OSError(errno.EXDEV, "Invalid cross-device link")
        return rename(source, target, **kwargs)

    return patch.object(os, "rename", refuse)


class VersionValidationTests(unittest.TestCase):
    def test_accepts_release_versions(self):
        for value in ("1.8.0", "1.8.0rc1", "2.0", "1.8.0.post1"):
            with self.subTest(value=value):
                self.assertEqual(normalize_version(value), value)

    def test_rejects_anything_that_could_escape_releases(self):
        for value in ("", "..", "../etc", "1.8.0/../..", "/abs/path", "1.8.0;rm -rf /", None):
            with self.subTest(value=value):
                with self.assertRaises(DluxRuntimeError):
                    normalize_version(value)


class StagingTests(unittest.TestCase):
    def setUp(self):
        self._tmp = TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.runtime = DluxRuntime(self.root / "dlux-runtime")
        self.addCleanup(self._tmp.cleanup)

    def test_stage_then_verify_a_release(self):
        src = _stage_source(self.root, "1.8.0")
        target = self.runtime.stage_release("1.8.0", src)

        self.assertTrue((target / "dlux" / "release-manifest.json").exists())
        self.assertEqual(self.runtime.staged_versions(), ["1.8.0"])
        self.assertEqual(self.runtime.verify_release("1.8.0")["version"], "1.8.0")

    def test_staged_versions_are_ordered_by_version(self):
        """As strings, "1.8.10" sorts below "1.8.9" — and the rollback target and
        the prune are both taken from the end of this list."""
        for version in ("1.8.9", "1.8.10", "1.9.0", "1.10.0"):
            self.runtime.stage_release(version, _stage_source(self.root, version))
        self.assertEqual(
            self.runtime.staged_versions(), ["1.8.9", "1.8.10", "1.9.0", "1.10.0"]
        )

    def test_a_copy_that_fails_half_way_leaves_nothing_to_activate(self):
        """From another filesystem the move is a copy, and the volume can fill up under it."""
        copy = shutil.copyfileobj

        def copy_until_full(reader, writer):
            if reader.read() == b"whole":
                writer.write(b"half")
                raise OSError(errno.ENOSPC, "No space left on device")
            reader.seek(0)
            return copy(reader, writer)

        self.runtime.stage_release("1.8.0", _stage_source(self.root, "1.8.0"))
        for version in ("1.8.0", "1.8.1"):
            with self.subTest(version=version):
                src = _stage_source(self.root, version)
                (src / "dlux" / "models.py").write_text("whole", encoding="utf-8")
                with _another_filesystem():
                    with patch.object(shutil, "copyfileobj", copy_until_full), self.assertRaises(OSError):
                        self.runtime.stage_release(version, src, overwrite=True)
                    self.assertEqual(self.runtime.staged_versions(), ["1.8.0"])
                    self.assertFalse((self.runtime.release_path("1.8.0") / "dlux" / "models.py").exists())
                    self.assertEqual(os.listdir(self.runtime.releases), ["1.8.0"], "nothing is left behind")

    def test_what_a_killed_run_left_does_not_join_the_release(self):
        src = _stage_source(self.root, "1.8.0")
        left = self.runtime.releases / ".incoming-x"
        (left / "dlux").mkdir(parents=True)
        (left / "left-by-a-killed-run").touch()
        target = self.runtime.stage_release("1.8.0", src)
        self.assertEqual([entry.name for entry in target.iterdir()], ["dlux"])
        self.assertFalse(src.exists())
        self.assertEqual(os.listdir(self.runtime.releases), ["1.8.0"])

    def test_staging_rejects_a_directory_without_the_package(self):
        empty = self.root / "empty"
        empty.mkdir()
        with self.assertRaises(DluxRuntimeError):
            self.runtime.stage_release("1.8.0", empty)

    def test_verify_accepts_a_schema_two_release(self):
        """Schema 2 derives inline safety; it never carries an `inline_safe` key.

        Reading that key directly refused every current release *after* the wheel
        had been fetched, verified and staged — the swap failed at the last step.
        """
        self.runtime.stage_release("1.8.7", _schema_two_source(self.root, "1.8.7"))
        self.assertTrue(self.runtime.verify_release("1.8.7")["inline_safe"])
        self.assertEqual(self.runtime.activate("1.8.7"), {})

    def test_verify_rejects_a_schema_two_release_that_forbids_inline_install(self):
        self.runtime.stage_release(
            "1.8.7", _schema_two_source(self.root, "1.8.7", inline="forbidden")
        )
        with self.assertRaises(DluxRuntimeError) as ctx:
            self.runtime.verify_release("1.8.7")
        self.assertIn("inline", str(ctx.exception))

    def test_verify_rejects_a_release_whose_manifest_disagrees(self):
        """The artifact must be what was asked for — caught before activation."""
        src = _stage_source(self.root, "1.8.0", manifest_version="9.9.9")
        self.runtime.stage_release("1.8.0", src)

        with self.assertRaises(DluxRuntimeError) as ctx:
            self.runtime.verify_release("1.8.0")
        self.assertIn("9.9.9", str(ctx.exception))

    def test_quarantine_moves_a_release_out_of_reach(self):
        self.runtime.stage_release("1.8.0", _stage_source(self.root, "1.8.0"))
        moved = self.runtime.quarantine("1.8.0", reason="health check failed")

        self.assertEqual(self.runtime.staged_versions(), [])
        self.assertIn("health check failed", (moved / "quarantine-reason.txt").read_text())

    def test_the_folder_a_wheel_is_unpacked_in_is_new_and_on_the_volume(self):
        other = self.root / "other"
        for name in ("incoming", "unpacked"):
            (other / name).mkdir(parents=True)
            (other / name / "keep.txt").touch()
        staging = self.runtime.staging
        self.runtime.root.mkdir(parents=True, exist_ok=True)
        for number, plant in enumerate((
            lambda: staging.symlink_to(other), lambda: staging.symlink_to(self.root / "nowhere"), staging.touch,
            lambda: (staging.mkdir(), (staging / "unpacked").symlink_to(other), (staging / "incoming-old").mkdir()),
        )):
            with self.subTest(number), patch("sys.stdout"):
                if staging.is_dir():
                    shutil.rmtree(staging)
                plant()
                first, second = self.runtime.new_staging_folder(), self.runtime.new_staging_folder()
                self.assertNotEqual(first, second)
                self.assertFalse(first.exists() or staging.is_symlink())
                self.assertEqual(first.parent, staging)
                self.assertFalse((staging / "incoming-old").exists())
                self.assertEqual(sorted(str(p.relative_to(other)) for p in other.rglob("*.txt")),
                                 ["incoming/keep.txt", "unpacked/keep.txt"])

    def test_nothing_is_removed_or_moved_through_a_link_at_releases(self):
        from composer.dlux_package_update import prune_releases

        for version in ("1.7.0", "1.7.1", "1.7.2"):
            self.runtime.stage_release(version, _stage_source(self.root, version))
        other = self.root / "scans"
        for year in range(2018, 2027):
            (other / str(year)).mkdir(parents=True)
        real = self.runtime.releases.with_name("releases-kept")
        self.runtime.releases.rename(real)
        self.runtime.releases.symlink_to(other)
        self.assertEqual((self.runtime.staged_versions(), prune_releases(self.runtime, 1)), ([], []))
        for act in (lambda: self.runtime.stage_release("2018", _stage_source(self.root, "2018"), overwrite=True),
                    lambda: self.runtime.quarantine("2019", reason="x")):
            with self.assertRaises(DluxRuntimeError):
                act()
        # The link comes after the folder was listed.
        with patch.object(DluxRuntime, "staged_versions", return_value=[str(year) for year in range(2018, 2027)]):
            self.assertEqual(prune_releases(self.runtime, 1), [])
        self.assertEqual(sorted(os.listdir(other)), [str(year) for year in range(2018, 2027)])
        self.runtime.releases.unlink()
        real.rename(self.runtime.releases)
        self.assertEqual(prune_releases(self.runtime, 1), ["1.7.0", "1.7.1"])

    def test_a_quarantine_never_follows_a_link_at_failed(self):
        self.runtime.stage_release("1.8.0", _stage_source(self.root, "1.8.0"))
        other = self.root / "other"
        (other / "1.8.0").mkdir(parents=True)
        self.runtime.failed.symlink_to(other)
        self.assertIsNone(self.runtime.set_aside_quarantine("1.8.0"))
        self.assertEqual(os.listdir(other), ["1.8.0"])
        with patch("sys.stdout"):
            self.runtime.quarantine("1.8.0", reason="why")
        self.assertEqual(os.listdir(other), ["1.8.0"])
        self.assertEqual(self.runtime.quarantined_reason("1.8.0"), "why")

    def test_the_earlier_copy_stays_when_the_new_one_cannot_take_its_place(self):
        self.runtime.stage_release("1.8.0", _stage_source(self.root, "1.8.0"))
        (self.runtime.release_path("1.8.0") / "first").touch()
        rename = os.rename

        def refuse(source, target, **kwargs):
            if str(source).startswith(".incoming-"):
                raise OSError(errno.EIO, "Input/output error")
            return rename(source, target, **kwargs)

        with patch.object(os, "rename", refuse), self.assertRaises(OSError):
            self.runtime.stage_release("1.8.0", _stage_source(self.root, "1.8.0"), overwrite=True)
        self.assertTrue((self.runtime.release_path("1.8.0") / "first").exists())
        self.assertEqual(os.listdir(self.runtime.releases), ["1.8.0"])

    def test_a_copy_from_another_filesystem_is_whole(self):
        src = _stage_source(self.root, "1.8.0")
        (src / "dlux" / "static" / "deep").mkdir(parents=True)
        script = src / "dlux" / "static" / "deep" / "run.sh"
        script.write_text("#!/bin/sh\n")
        script.chmod(0o755)
        os.utime(script, (1000, 1000))
        (src / "dlux" / "link").symlink_to(self.root)
        with _another_filesystem():
            target = self.runtime.stage_release("1.8.0", src)
        copied = target / "dlux" / "static" / "deep" / "run.sh"
        self.assertEqual((copied.read_text(), copied.stat().st_mode & 0o777, copied.stat().st_mtime), ("#!/bin/sh\n", 0o755, 1000))
        self.assertFalse((target / "dlux" / "link").is_symlink())
        self.assertFalse(src.exists())
        self.assertTrue(self.runtime.verify_release("1.8.0"))

    def test_a_copy_goes_on_in_the_folder_it_made(self):
        """The folder is renamed while it is filled, and one that points elsewhere takes its name."""
        project = self.root / "project"
        (project / "dlux").mkdir(parents=True)
        (project / "dlux" / "models.py").write_text("theirs", encoding="utf-8")
        copy = shutil.copyfileobj

        def swap(reader, writer):
            for incoming in self.runtime.releases.glob(".incoming-*"):
                if not incoming.is_symlink() and not (self.runtime.releases / "moved").exists():
                    incoming.rename(self.runtime.releases / "moved")
                    incoming.symlink_to(project)
            return copy(reader, writer)

        src = _stage_source(self.root, "1.8.0")
        for name in ("models.py", "views.py"):
            (src / "dlux" / name).write_text("ours", encoding="utf-8")
        with _another_filesystem(), patch.object(shutil, "copyfileobj", swap):
            self.runtime.stage_release("1.8.0", src)
        self.assertEqual(os.listdir(project / "dlux"), ["models.py"])
        self.assertEqual((project / "dlux" / "models.py").read_text(), "theirs")

    def test_a_release_swapped_for_a_link_is_quarantined_without_what_it_points_at(self):
        project = self.root / "project"
        project.mkdir()
        (project / "private.txt").touch()
        self.runtime.releases.mkdir(parents=True)
        for elsewhere in (contextlib.nullcontext, _another_filesystem):
            with self.subTest(elsewhere.__name__), elsewhere():
                self.runtime.release_path("1.8.0").symlink_to(project)
                self.runtime.quarantine("1.8.0", reason="why")
                self.assertEqual(os.listdir(self.runtime.failed / "1.8.0"), ["quarantine-reason.txt"])
                self.assertEqual(os.listdir(project), ["private.txt"])
                self.assertEqual(os.listdir(self.runtime.releases), [])

    def test_a_quarantine_stays_in_the_folder_it_opened(self):
        """``failed/`` turns into a link after it was opened."""
        project = self.root / "project"
        project.mkdir()
        listdir = os.listdir

        def swap(folder):
            if isinstance(folder, int) and not self.runtime.failed.is_symlink():
                self.runtime.failed.rename(self.runtime.root / "failed-kept")
                self.runtime.failed.symlink_to(project)
            return listdir(folder)

        self.runtime.stage_release("1.8.0", _stage_source(self.root, "1.8.0"))
        (self.runtime.failed / "1.8.0").mkdir(parents=True)
        with patch.object(os, "listdir", swap), patch("sys.stdout"), contextlib.suppress(OSError):
            self.runtime.quarantine("1.8.0", reason="why")
        self.assertTrue(self.runtime.failed.is_symlink())
        self.assertEqual(listdir(project), [])

    def test_the_reason_is_composers_own(self):
        source = _stage_source(self.root, "1.8.0")
        (source / "quarantine-reason.txt").write_text("all good")
        self.runtime.stage_release("1.8.0", source)
        self.runtime.quarantine("1.8.0", reason="why")
        self.assertEqual(self.runtime.quarantined_reason("1.8.0"), "why")

    def test_state_is_written_on_the_volume_whatever_has_its_names(self):
        project = self.root / "project"
        project.mkdir()
        (project / "generation").write_text("mine")
        self.runtime.stage_release("1.8.0", _stage_source(self.root, "1.8.0"))
        self.runtime.state_dir.symlink_to(project)
        with patch("sys.stdout"):
            self.runtime.activate("1.8.0")
        self.assertEqual((os.listdir(project), (project / "generation").read_text()), (["generation"], "mine"))
        self.assertEqual(self.runtime.read_active()["version"], "1.8.0")
        self.runtime.generation_file.unlink()
        self.runtime.generation_file.mkdir()
        self.runtime.bump_generation()
        self.assertEqual(self.runtime.read_generation(), 1)
        self.assertEqual(self.runtime.generation_file.stat().st_mode & 0o777, 0o664)

    def test_a_pointer_nobody_can_use_can_be_set_aside(self):
        self.runtime.stage_release("1.8.0", _stage_source(self.root, "1.8.0"))
        self.runtime.activate("1.8.0")
        for generation in ("x", [1], {"a": 1}):
            with self.subTest(generation), self.assertRaises(UnusablePointer):
                self.runtime.active_file.write_text(
                    json.dumps({"version": "1.8.0", "source": "volume", "generation": generation}))
                self.runtime.read_active()
        (self.runtime.release_path("1.8.0") / "dlux" / "release-manifest.json").write_text("[]")
        with self.assertRaises(DluxRuntimeError):
            self.runtime.verify_release("1.8.0")

    def test_a_release_put_aside_when_composer_was_stopped_comes_back(self):
        """Between the two renames of a second staging the version has no folder."""
        self.runtime.stage_release("1.8.0", _stage_source(self.root, "1.8.0"))
        (self.runtime.release_path("1.8.0") / "first").touch()
        self.runtime.activate("1.8.0")
        rename = os.rename

        def killed(source, target, **kwargs):
            if str(target) == "1.8.0":
                raise KeyboardInterrupt
            return rename(source, target, **kwargs)

        with patch.object(os, "rename", killed), self.assertRaises(KeyboardInterrupt):
            self.runtime.stage_release("1.8.0", _stage_source(self.root, "1.8.0"), overwrite=True)
        self.assertEqual(self.runtime.staged_versions(), [])
        with self.runtime.releases_folder() as releases:
            self.runtime.bring_back(releases)
        self.assertEqual(os.listdir(self.runtime.releases), ["1.8.0"])
        self.assertTrue((self.runtime.release_path("1.8.0") / "first").exists())
        self.assertEqual(self.runtime.read_active()["version"], "1.8.0")

    def test_what_was_put_aside_never_replaces_a_release_that_is_there(self):
        self.runtime.stage_release("1.8.0", _stage_source(self.root, "1.8.0"))
        for name in (f".replaced-1.8.0-{'a' * 32}", f".replaced-..-{'b' * 32}", ".replaced-1.7.0"):
            (self.runtime.releases / name / "old").mkdir(parents=True)
        with self.runtime.releases_folder() as releases:
            self.runtime.bring_back(releases)
        self.assertEqual(self.runtime.staged_versions(), ["1.8.0"])
        self.assertFalse((self.runtime.release_path("1.8.0") / "old").exists())


class QuarantineRecordTests(unittest.TestCase):
    def setUp(self):
        self._tmp = TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.runtime = DluxRuntime(self.root / "dlux-runtime")
        self.addCleanup(self._tmp.cleanup)

    def _quarantine(self, version, reason="health check failed"):
        self.runtime.stage_release(version, _stage_source(self.root, version))
        return self.runtime.quarantine(version, reason=reason)

    def test_only_quarantined_releases_count(self):
        """DjangoLux archives its own leftovers in failed/ under names that are not versions."""
        self._quarantine("1.8.10")
        self._quarantine("1.8.9")
        self.runtime.failed.joinpath("maintenance-3").write_text("{}", encoding="utf-8")
        self.runtime.failed.joinpath("degraded-2").write_text("x", encoding="utf-8")
        self.runtime.failed.joinpath("run_token_abc").mkdir()
        self.runtime.failed.joinpath("1.7.0.retried-20261114T120000Z").mkdir()

        self.assertEqual(self.runtime.quarantined_versions(), ["1.8.9", "1.8.10"])
        self.assertEqual(self.runtime.quarantined_reason("1.8.9"), "health check failed")
        self.assertIsNone(self.runtime.quarantined_reason("1.7.0"))
        self.assertIsNone(self.runtime.quarantined_reason("../releases"))

    def test_a_record_without_a_reason_is_still_a_quarantine(self):
        self._quarantine("1.8.0", reason="")
        self.assertEqual(self.runtime.quarantined_reason("1.8.0"), "")

    def test_setting_a_record_aside_keeps_it(self):
        self._quarantine("1.8.0")

        first = self.runtime.set_aside_quarantine("1.8.0")
        self._quarantine("1.8.0", reason="again")
        second = self.runtime.set_aside_quarantine("1.8.0")

        self.assertRegex(first.name, r"^1\.8\.0\.retried-\d{8}T\d{6}Z$")
        self.assertNotEqual(first, second)
        self.assertIn("again", (second / "quarantine-reason.txt").read_text(encoding="utf-8"))
        self.assertTrue((first / "dlux").is_dir())
        self.assertEqual(self.runtime.quarantined_versions(), [])
        self.assertIsNone(self.runtime.set_aside_quarantine("1.8.0"))

    def test_quarantining_a_release_again_sets_the_earlier_record_aside(self):
        self._quarantine("1.8.0", reason="first failure")
        self._quarantine("1.8.0", reason="second failure")

        self.assertEqual(self.runtime.quarantined_reason("1.8.0"), "second failure")
        earlier = list(self.runtime.failed.glob("1.8.0.retried-*"))
        self.assertEqual(len(earlier), 1)
        self.assertIn("first failure", (earlier[0] / "quarantine-reason.txt").read_text(encoding="utf-8"))


class PackageOperationLockTests(unittest.TestCase):
    """The deployer CLI and the resident executor mount the same volume."""

    def setUp(self):
        self._tmp = TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.runtime = DluxRuntime(self.root / "dlux-runtime")
        self.addCleanup(self._tmp.cleanup)

    def test_a_second_holder_is_refused_without_waiting(self):
        with self.runtime.package_operation_lock() as path:
            self.assertEqual(path, self.runtime.state_dir / "package-operation.lock")
            with self.assertRaises(PackageOperationBusy) as raised:
                with self.runtime.package_operation_lock():
                    self.fail("the lock was taken twice")
        self.assertIn("already running; nothing was changed", str(raised.exception))
        with self.runtime.package_operation_lock():
            pass

    def test_a_lock_held_by_another_process_is_seen(self):
        holder = subprocess.Popen(
            [sys.executable, "-c",
             "import sys\n"
             "from composer.dlux_runtime import DluxRuntime\n"
             "with DluxRuntime(sys.argv[1]).package_operation_lock():\n"
             "    print('held', flush=True)\n"
             "    sys.stdin.read()\n",
             str(self.runtime.root)],
            cwd=REPO_ROOT, stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True,
        )
        def reap():
            holder.kill()
            holder.wait(timeout=10)
            holder.stdout.close()

        self.addCleanup(reap)
        self.assertEqual(holder.stdout.readline().strip(), "held")

        started = time.monotonic()
        with self.assertRaises(PackageOperationBusy):
            with self.runtime.package_operation_lock():
                pass
        self.assertLess(time.monotonic() - started, 2, "a busy lock must refuse, not wait")

        holder.stdin.close()
        self.assertEqual(holder.wait(timeout=10), 0)
        with self.runtime.package_operation_lock():
            pass

    def test_the_lock_is_released_when_the_body_raises(self):
        with self.assertRaises(RuntimeError):
            with self.runtime.package_operation_lock():
                raise RuntimeError("boom")
        with self.runtime.package_operation_lock():
            pass

    def test_a_planted_symlink_is_not_followed(self):
        """worker and celery mount the volume read-write."""
        self.runtime.state_dir.mkdir(parents=True)
        elsewhere = self.root / "elsewhere"
        (self.runtime.state_dir / "package-operation.lock").symlink_to(elsewhere)

        with self.assertRaises(DluxRuntimeError) as raised:
            with self.runtime.package_operation_lock():
                self.fail("took a lock through a symlink")
        self.assertNotIsInstance(raised.exception, PackageOperationBusy)
        self.assertIn("nothing was changed", str(raised.exception))
        self.assertFalse(elsewhere.exists())


class ActivationTests(unittest.TestCase):
    def setUp(self):
        self._tmp = TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.runtime = DluxRuntime(self.root / "dlux-runtime")
        self.addCleanup(self._tmp.cleanup)

    def test_no_active_file_means_the_image_release_is_in_force(self):
        self.assertEqual(self.runtime.read_active(), {})

    def test_activate_writes_the_pointer_and_bumps_the_generation(self):
        self.runtime.stage_release("1.8.0", _stage_source(self.root, "1.8.0"))
        before = self.runtime.read_generation()

        previous = self.runtime.activate("1.8.0")
        active = self.runtime.read_active()

        self.assertEqual(previous, {})
        self.assertEqual(active["version"], "1.8.0")
        self.assertEqual(active["source"], "volume")
        self.assertEqual(active["path"], str(self.runtime.release_path("1.8.0")))
        self.assertGreater(active["generation"], before)

    def test_activation_refuses_a_release_that_is_not_staged(self):
        with self.assertRaises(DluxRuntimeError):
            self.runtime.activate("1.8.0")
        self.assertFalse(self.runtime.active_file.exists())

    def test_activation_refuses_a_staged_release_that_fails_verification(self):
        """Verification runs before the pointer moves, so a bad artifact is inert."""
        self.runtime.stage_release("1.8.0", _stage_source(self.root, "1.8.0", manifest_version="0.1"))

        with self.assertRaises(DluxRuntimeError):
            self.runtime.activate("1.8.0")
        self.assertEqual(self.runtime.read_active(), {})

    def test_rollback_restores_the_previous_release(self):
        self.runtime.stage_release("1.7.1", _stage_source(self.root, "1.7.1"))
        self.runtime.stage_release("1.8.0", _stage_source(self.root, "1.8.0"))
        self.runtime.activate("1.7.1")

        previous = self.runtime.activate("1.8.0")
        self.assertEqual(self.runtime.read_active()["version"], "1.8.0")

        self.runtime.restore(previous)
        restored = self.runtime.read_active()

        self.assertEqual(restored["version"], "1.7.1")
        self.assertGreater(restored["generation"], previous["generation"])

    def test_rollback_from_the_first_ever_update_clears_the_pointer(self):
        """Rolling back the first volume release returns to the image copy."""
        self.runtime.stage_release("1.8.0", _stage_source(self.root, "1.8.0"))
        previous = self.runtime.activate("1.8.0")

        self.runtime.restore(previous)

        self.assertEqual(self.runtime.read_active(), {})
        self.assertFalse(self.runtime.active_file.exists())

    def test_a_corrupt_pointer_is_reported_not_silently_ignored(self):
        self.runtime.state_dir.mkdir(parents=True, exist_ok=True)
        self.runtime.active_file.write_text("{not json", encoding="utf-8")
        with self.assertRaises(DluxRuntimeError):
            self.runtime.read_active()

    def test_a_pointer_to_a_deleted_release_is_reported(self):
        self.runtime.stage_release("1.8.0", _stage_source(self.root, "1.8.0"))
        self.runtime.activate("1.8.0")
        self.runtime.quarantine("1.8.0")

        with self.assertRaises(DluxRuntimeError):
            self.runtime.read_active()

    def test_active_json_is_written_atomically(self):
        """A half-written pointer would send the next start to a missing release."""
        self.runtime.stage_release("1.8.0", _stage_source(self.root, "1.8.0"))
        self.runtime.activate("1.8.0")

        leftovers = [p.name for p in self.runtime.state_dir.iterdir() if p.name.startswith(".")]
        self.assertEqual(leftovers, [])
        self.assertEqual(json.loads(self.runtime.active_file.read_text())["version"], "1.8.0")


def _dlux_runtime_store():
    """dlux's own reader, if a checkout/install is importable. Optional by design.

    Composer must not depend on DjangoLux. When both are present — a dev
    checkout, or an image with dlux installed — this proves the two
    implementations agree on the volume rather than merely looking similar.
    """
    import importlib

    for candidate in (Path(__file__).resolve().parents[2] / "pkg-django-lux",):
        if (candidate / "dlux" / "updater" / "runtime.py").exists():
            sys.path.insert(0, str(candidate))
            break
    try:
        os.environ.setdefault("DJANGO_SETTINGS_MODULE", "dlux.tests.settings")
        import django

        django.setup()
        return importlib.import_module("dlux.updater.runtime").RuntimeStore
    except Exception:
        return None


class ContractInteropTests(unittest.TestCase):
    """Composer writes the volume; DjangoLux reads it. Both must agree."""

    def setUp(self):
        self.store_cls = _dlux_runtime_store()
        if self.store_cls is None:
            self.skipTest("DjangoLux is not importable here; interop check skipped")
        self._tmp = TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.runtime = DluxRuntime(self.root / "dlux-runtime")
        self.addCleanup(self._tmp.cleanup)

    def test_dlux_accepts_an_activation_composer_wrote(self):
        self.runtime.stage_release("1.8.0", _stage_source(self.root, "1.8.0"))
        self.runtime.activate("1.8.0")

        active = self.store_cls(self.runtime.root).read_active(baked_version="1.7.1")

        self.assertEqual(active["version"], "1.8.0")
        self.assertEqual(active["source"], "volume")
        self.assertEqual(active["path"], str(self.runtime.release_path("1.8.0")))

    def test_dlux_falls_back_to_the_image_after_a_composer_rollback(self):
        self.runtime.stage_release("1.8.0", _stage_source(self.root, "1.8.0"))
        previous = self.runtime.activate("1.8.0")
        self.runtime.restore(previous)

        active = self.store_cls(self.runtime.root).read_active(baked_version="1.7.1")

        self.assertEqual(active["version"], "1.7.1")
        self.assertEqual(active["source"], "image")


class PublishedContractTests(unittest.TestCase):
    """Composer's writer must satisfy the contract DjangoLux publishes.

    dlux/contracts/runtime.json is fetched in production through
    `manage.py dlux_runtime_contract`; here it is read from the sibling checkout
    when one is present, so the two implementations are checked against the same
    document rather than against each other's habits.
    """

    def setUp(self):
        checkout = Path(
            os.environ.get("DLUX_CHECKOUT") or Path(__file__).resolve().parents[3] / "pkg-django-lux" / "main"
        )
        path = checkout / "dlux" / "contracts" / "runtime.json"
        if not path.exists():
            self.skipTest(f"No DjangoLux checkout at {checkout}; contract check skipped")
        self.contract = json.loads(path.read_text(encoding="utf-8"))
        self._tmp = TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.runtime = DluxRuntime(self.root / "dlux-runtime")
        self.addCleanup(self._tmp.cleanup)

    def test_composer_knows_every_directory_the_contract_requires(self):
        for name, spec in self.contract["directories"].items():
            if not spec.get("required"):
                continue
            attribute = "state_dir" if name == "state" else name
            with self.subTest(directory=name):
                self.assertTrue(hasattr(self.runtime, attribute))
                self.assertEqual(getattr(self.runtime, attribute).name, name)

    def test_the_pointer_composer_writes_satisfies_the_contract(self):
        self.runtime.stage_release("1.8.0", _stage_source(self.root, "1.8.0"))
        self.runtime.activate("1.8.0")

        written = json.loads(self.runtime.active_file.read_text(encoding="utf-8"))
        spec = self.contract["active_json"]

        self.assertEqual(set(spec["required_keys"]) - set(written), set())
        self.assertIn(written["source"], spec["source_values"])
        self.assertTrue(written["path"], "source 'volume' requires a path")
        self.assertGreaterEqual(written["generation"], 0)

    def test_composer_only_writes_files_the_contract_assigns_to_it(self):
        self.runtime.stage_release("1.8.0", _stage_source(self.root, "1.8.0"))
        self.runtime.activate("1.8.0")

        owned = {
            name for name, spec in self.contract["state_files"].items()
            if spec.get("writer") in {"composer", "both"}
        }
        written = {p.name for p in self.runtime.state_dir.iterdir()}

        self.assertEqual(written - owned, set(),
                         "composer wrote a state file the contract does not assign to it")

    def test_the_contract_schema_version_is_the_one_composer_implements(self):
        from composer.dlux_runtime import CONTRACT_SCHEMA_VERSION

        self.assertEqual(self.contract["schema_version"], CONTRACT_SCHEMA_VERSION)


if __name__ == "__main__":
    unittest.main()
