"""The runtime volume, while another service that writes it swaps what stands at the names Composer uses.

Each test gives a name another meaning between two steps, at the moment the code is known to be between them.
"""

import errno
import hashlib
import io
import json
import os
import tempfile
import unittest
import zipfile
from pathlib import Path
from unittest.mock import patch

from composer import app_permissions, maintenance_page, relay, safe_files, volume_files
from composer.dlux_package_stage import prune_downloads, StagedRelease
from composer.dlux_package_update import apply_package_update
from composer.dlux_release_source import ReleaseSourceError, unpack
from composer.dlux_runtime import DluxRuntime


def wheel(extra=(), version="1.8.0"):
    data = io.BytesIO()
    with zipfile.ZipFile(data, "w") as archive:
        archive.writestr("dlux/release-manifest.json", json.dumps({"schema_version": 1, "version": version, "inline_safe": True}))
        for name in extra:
            archive.writestr(name, "x")
    return data.getvalue()


class _Volume(unittest.TestCase):
    def setUp(self):
        holder = tempfile.TemporaryDirectory()
        self.addCleanup(holder.cleanup)
        self.base = Path(holder.name)
        self.root = self.base / "volume"
        self.state = self.root / "state"
        self.state.mkdir(parents=True)
        known = patch.object(volume_files, "_ROOTS", set())
        known.start()
        self.addCleanup(known.stop)
        volume_files.volume_root(self.root)
        self.outside = self.base / "outside"
        self.outside.mkdir()
        for name in ("credentials.json", "relay-keys.json", "agent.sqlite3"):
            (self.outside / name).write_text("precious")
            os.utime(self.outside / name, (0, 0))
        self.before = self.listed(self.outside)
        quiet = patch("sys.stdout")
        quiet.start()
        self.addCleanup(quiet.stop)

    def listed(self, folder):
        return {path.name: (path.stat().st_mode, path.read_text()) for path in sorted(folder.iterdir()) if path.is_file()}

    def swap(self, folder):
        """``folder`` gets another name and a link to the folder outside takes its place."""
        folder.rename(folder.with_name(f"{folder.name}-taken-{os.urandom(3).hex()}"))
        folder.symlink_to(self.outside)

    def assertOutsideUntouched(self):
        self.assertEqual(self.listed(self.outside), self.before)


class PathTests(_Volume):
    def test_a_document_is_written_in_the_folder_that_was_opened(self):
        make = volume_files.new_file

        def swapped(folder, names):
            if not self.state.is_symlink():
                self.swap(self.state)
            return make(folder, names)

        with patch.object(volume_files, "new_file", swapped):
            safe_files.atomic_write_json(self.state / "credentials.json", {"a": 1})
        self.assertOutsideUntouched()

    def test_no_folder_on_the_way_is_followed(self):
        """``O_NOFOLLOW`` alone guards only the last name."""
        self.swap(self.state)
        safe_files.atomic_write_json(self.state / "agent" / "status.json", {"a": 1})
        self.assertOutsideUntouched()
        self.assertFalse((self.outside / "agent").exists())
        self.assertTrue((self.state / "agent" / "status.json").is_file())

    def test_nothing_is_read_through_a_link(self):
        self.swap(self.state)
        with self.assertRaises(OSError):
            safe_files.read_bounded(self.state / "credentials.json")

    def test_the_root_may_be_a_link_and_an_operators_path_is_used_as_written(self):
        (self.base / "mounted").symlink_to(self.root)
        volume_files.volume_root(self.base / "mounted")
        safe_files.atomic_write_text(self.base / "mounted" / "state" / "x", "on the volume")
        self.assertEqual((self.state / "x").read_text(), "on the volume")
        (self.base / "mine").symlink_to(self.outside)
        safe_files.atomic_write_text(self.base / "mine" / "status.json", "ours")
        self.assertEqual((self.outside / "status.json").read_text(), "ours")

    @unittest.skipIf(os.geteuid() == 0, "root may use every folder")
    def test_a_folder_that_cannot_be_used_is_made_again_but_never_the_state(self):
        for folder, mode in ((self.state / "agent", 0), (self.state / "relay", 0o500), (self.root / "downloads", 0)):
            with self.subTest(folder.name):
                folder.mkdir()
                folder.chmod(mode)
                volume_files.volume_folder(folder)
                (folder / "x").touch()
                folder.with_name(f"{folder.name}.refused").chmod(0o700)
        self.state.chmod(0)
        try:
            with self.assertRaisesRegex(PermissionError, "check --fix.*volume/state"):
                volume_files.volume_folder(self.state)
        finally:
            self.state.chmod(0o755)
        self.assertFalse((self.root / "state.refused").exists())


class RelayTests(_Volume):
    def test_the_spool_is_never_swept_or_archived_elsewhere(self):
        for name in ("requests", "results", "processed"):
            for after in ("_publish", "_sweep"):
                with self.subTest(name=name, after=after):
                    responder = relay.RelayResponder(self.state, self.base / "agent", None)
                    step = getattr(responder, after)

                    def swapped(*args):
                        folder = responder.root / name
                        if folder.is_dir() and not folder.is_symlink():
                            self.swap(folder)
                        return step(*args)

                    with patch.object(responder, after, swapped):
                        responder.answer()
                        responder.answer()
                    self.assertOutsideUntouched()


class MaintenancePageTests(_Volume):
    def setUp(self):
        super().setUp()
        self.project = self.base / "project"
        self.project.mkdir()
        self.served = maintenance_page.published_dir(self.root)

    def publish(self):
        maintenance_page.publish(self.root, self.project)

    def test_the_page_is_never_published_elsewhere(self):
        self.publish()
        self.served.with_name("maintenance.refused").symlink_to(self.outside)
        (self.served / "stray").touch()
        mirror = maintenance_page._mirror

        def swapped(*args):
            self.swap(self.served)
            return mirror(*args)

        with patch.object(maintenance_page, "_mirror", swapped):
            self.publish()
        self.assertOutsideUntouched()
        self.publish()
        self.assertTrue((self.served / "index.html").is_file() and not self.served.is_symlink())
        self.assertOutsideUntouched()

    def test_what_composer_did_not_publish_leaves_the_folder(self):
        self.publish()
        (self.served / "stray").write_text("x")
        self.publish()
        self.assertEqual(sorted(path.name for path in self.served.iterdir()), sorted(maintenance_page.BUNDLE_FILES))
        [kept] = self.served.with_name("maintenance.refused").iterdir()
        self.assertTrue(kept.name.startswith("stray-"))


class WheelTests(_Volume):
    def setUp(self):
        super().setUp()
        self.runtime = DluxRuntime(self.root)
        self.runtime.downloads.mkdir()
        self.name = "django_lux-1.8.0-py3-none-any.whl"
        (self.runtime.downloads / self.name).write_bytes(wheel())

    def staged(self):
        return StagedRelease(self.runtime, filename=self.name, sha256=hashlib.sha256(wheel()).hexdigest(), version="1.8.0")

    def test_the_wheel_that_was_checked_is_the_one_that_is_unpacked(self):
        from composer import dlux_package_stage

        path = self.runtime.downloads / self.name
        for plant in (lambda: os.mkfifo(path), lambda: path.write_bytes(wheel(["dlux/planted.py"]))):
            with self.subTest(plant):
                if path.exists():
                    path.unlink()
                path.write_bytes(wheel())
                assess = dlux_package_stage.release_source.assess

                def swapped(*args):
                    path.unlink()
                    plant()
                    return assess(*args)

                with patch.object(dlux_package_stage.release_source, "assess", swapped):
                    _candidate, unpacked = self.staged().obtain()
                self.assertEqual(os.listdir(unpacked / "dlux"), ["release-manifest.json"])

    def test_a_pipe_in_its_place_is_refused_at_once(self):
        (self.runtime.downloads / self.name).unlink()
        os.mkfifo(self.runtime.downloads / self.name)
        with self.assertRaises(ReleaseSourceError):
            self.staged().obtain()

    def test_old_wheels_are_removed_in_the_folder_that_was_opened(self):
        (self.runtime.downloads / "old.whl").touch()
        (self.outside / "old.whl").write_text("theirs")
        listdir = os.listdir

        def swapped(folder):
            names = listdir(folder)
            if not self.runtime.downloads.is_symlink():
                self.swap(self.runtime.downloads)
            return names

        with patch.object(os, "listdir", swapped):
            self.assertEqual(prune_downloads(self.runtime, self.name, keep=0), ["old.whl"])
        self.assertTrue((self.outside / "old.whl").exists())

    def test_a_wheel_that_lists_a_file_twice_is_refused(self):
        with self.assertWarns(UserWarning):
            twice = wheel(["dlux/a.py", "dlux/a.py"])
        with self.assertRaisesRegex(ReleaseSourceError, "a.py' twice"):
            unpack(io.BytesIO(twice), self.base / "unpacked")
        self.assertFalse((self.base / "unpacked").exists())


class SpaceTests(_Volume):
    def update(self, **source):
        class Source:
            @staticmethod
            def obtain(*_args, **_kwargs):
                return source["obtain"]()

        return apply_package_update(DluxRuntime(self.root), restart=lambda: (True, ""), health_check=lambda: (True, ""),
                                    target_version="1.8.0", source=Source)

    def test_what_a_stopped_run_left_is_gone_before_the_next_one_needs_the_space(self):
        releases = self.root / "releases"
        for name in (f".incoming-{'a' * 32}", f".replaced-1.7.0-{'b' * 32}", "1.7.0"):
            (releases / name / "dlux").mkdir(parents=True)
        seen = []

        def obtain():
            seen.extend(os.listdir(releases))
            raise ReleaseSourceError("no")

        self.update(obtain=obtain)
        self.assertEqual(seen, ["1.7.0"])

    def test_a_full_volume_is_named(self):
        from composer.dlux_release_source import ReleaseCandidate

        unpacked = unpack(io.BytesIO(wheel()), self.base / "unpacked")
        with patch.object(DluxRuntime, "stage_release", side_effect=OSError(errno.ENOSPC, "No space left on device")):
            result = self.update(obtain=lambda: (ReleaseCandidate("1.8.0", "x.whl", "", "0" * 64), unpacked))
        self.assertFalse(result.ok)
        self.assertIn("runtime volume is full", result.message)
        self.assertIn("Free space", result.message)


class GrantTests(_Volume):
    @unittest.skipUnless(hasattr(os, "O_PATH"), "the grant runs in a Linux container")
    def test_the_file_that_was_looked_at_is_the_one_that_is_changed(self):
        entry = self.state / "file"
        entry.touch(mode=0o600)
        seen = os.lstat(entry)
        app_permissions.data_walk._grant(str(entry), seen, None, 0o640)
        self.assertEqual(entry.stat().st_mode & 0o777, 0o640)
        for plant in (lambda: entry.symlink_to(self.outside / "credentials.json"), lambda: entry.touch(mode=0o600)):
            entry.rename(self.state / os.urandom(3).hex())
            plant()
            with self.assertRaises(OSError):
                app_permissions.data_walk._grant(str(entry), seen, None, 0o666)
        self.assertOutsideUntouched()


if __name__ == "__main__":
    unittest.main()
