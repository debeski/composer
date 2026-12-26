"""The runtime volume, while another service that writes it swaps what stands at the names Composer uses.

Each test gives a name another meaning between two steps, at the moment the code is known to be between them.
"""

import errno
import hashlib
import io
import json
import os
import subprocess
import sys
import tempfile
import threading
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
        for name in ("_ROOTS", "_LINKED", "_DECIDED"):
            known = patch.object(volume_files.roots, name, set())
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

        with patch.object(volume_files.files, "new_file", swapped):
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
                safe_files.atomic_write_text(folder / "x", "x")
                folder.with_name(f"{folder.name}.refused").chmod(0o700)
        self.state.chmod(0)
        try:
            with self.assertRaisesRegex(PermissionError, "check --fix.*volume/state"):
                volume_files.volume_folder(self.state)
        finally:
            self.state.chmod(0o755)
        self.assertFalse((self.root / "state.refused").exists())

    @unittest.skipIf(os.geteuid() == 0, "root may use every folder")
    def test_a_folder_that_is_only_read_is_left_as_it_is(self):
        """An app that keeps ``state/agent/results`` for itself: Composer has nothing to write there."""
        results = self.state / "agent" / "results"
        results.mkdir(parents=True)
        (results / "one.json").write_text("{}")
        for folder in (results, self.state / "agent"):
            folder.chmod(0o555)
        try:
            volume_files.volume_folder(results)
            self.assertEqual(safe_files.read_bounded(results / "one.json"), b"{}")
            self.assertEqual(os.listdir(self.state), ["agent"])
            # Something new has to be made in ``agent/`` now: that one makes way, and no folder above it.
            safe_files.atomic_write_text(self.state / "agent" / "requests" / "x", "x")
            self.assertEqual(sorted(os.listdir(self.state)), ["agent", "agent.refused"])
            self.assertEqual(os.listdir(self.root), ["state"])
        finally:
            for folder in (self.state / "agent", self.state / "agent.refused", self.state / "agent.refused" / "results", results):
                if folder.exists():
                    folder.chmod(0o755)

    @unittest.skipIf(os.geteuid() == 0, "root may use every folder")
    def test_an_operators_folders_beside_a_state_folder_are_theirs(self):
        app = self.base / "srv"
        (app / "state").mkdir(parents=True)
        (app / "www").mkdir()
        (app / "www" / "index.html").touch()
        volume_files.volume_of(app / "state")
        (app / "www").chmod(0o555)
        try:
            with self.assertRaises(OSError):
                safe_files.atomic_write_text(app / "www" / "deploy.json", "x")
        finally:
            (app / "www").chmod(0o755)
        self.assertEqual(sorted(os.listdir(app)), ["state", "www"])
        volume_files.volume_of("/state")
        self.assertNotIn("/", volume_files.roots._ROOTS)

    @unittest.skipIf(os.geteuid() == 0 or not hasattr(os, "O_PATH"), "needs Linux and a user")
    def test_an_operators_folder_that_may_be_entered_but_not_listed_is_enough(self):
        drop = self.base / "drop"
        drop.mkdir()
        drop.chmod(0o333)
        try:
            safe_files.atomic_write_text(drop / "deploy.json", "x")
        finally:
            drop.chmod(0o755)
        self.assertEqual(os.listdir(drop), ["deploy.json"])

    def test_an_operators_own_linked_state_folder_and_its_neighbours_are_used(self):
        """`agent watch --trigger-file /srv/app/state/req.json` on a server that keeps these folders elsewhere."""
        app = self.base / "app"
        app.mkdir()
        for name in ("state", "logs"):
            (self.base / f"real-{name}").mkdir()
            (app / name).symlink_to(self.base / f"real-{name}")
        volume_files.volume_of(app / "state")
        safe_files.atomic_write_text(app / "state" / "req.json.ack", "x")
        safe_files.atomic_write_text(app / "logs" / "log.txt", "x")
        self.assertTrue((self.base / "real-state" / "req.json.ack").is_file() and (self.base / "real-logs" / "log.txt").is_file())
        self.assertTrue((app / "state").is_symlink())
        (self.base / "real-state" / "agent").symlink_to(self.outside)
        safe_files.atomic_write_text(app / "state" / "agent" / "credentials.json", "x")
        self.assertOutsideUntouched()

    def test_the_outermost_volume_counts(self):
        """A folder of the agent below ``state/`` is known too, and ``state/`` can still be swapped."""
        volume_files.volume_root(self.state / "agent")
        self.swap(self.state)
        safe_files.atomic_write_text(self.state / "agent" / "requests" / "x", "x")
        self.assertFalse((self.outside / "agent").exists())

    def test_what_is_no_folder_at_all_is_replaced_outside_a_volume_too(self):
        chosen = self.base / "bridge"
        for plant in (chosen.touch, lambda: chosen.symlink_to(self.base / "nowhere")):
            if chosen.is_dir():
                chosen.rename(self.base / os.urandom(3).hex())
            plant()
            self.assertTrue(volume_files.volume_folder(chosen).is_dir())
            self.assertFalse(chosen.is_symlink())

    def test_a_child_process_learns_where_the_state_is(self):
        """The agent's own folder is swapped; only a child that was told treats it as part of a volume."""
        (self.state / "agent").symlink_to(self.outside)
        code = "import sys; from composer import safe_files; safe_files.atomic_write_text(sys.argv[1], 'x')"
        done = subprocess.run([sys.executable, "-c", code, str(self.state / "agent" / "credentials.json")], capture_output=True, text=True,
                              cwd=Path(__file__).resolve().parent.parent, env={**os.environ, volume_files.STATE_VARIABLE: str(self.state)})
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertOutsideUntouched()


    def test_a_child_goes_by_what_its_parent_saw(self):
        """The watcher runs `composer update`; by then an app may have put a link where ``state/`` was."""
        real = self.base / "real-state"
        real.mkdir()
        operators = self.base / "app" / "state"
        operators.parent.mkdir()
        operators.symlink_to(real)
        volume_files.volume_of(self.state)
        volume_files.volume_of(operators)
        code = ("import sys; from composer import safe_files\n"
                "try: safe_files.atomic_write_text(sys.argv[1], 'x')\n"
                "except OSError: pass")
        self.swap(self.state)
        for state in (self.state, operators):
            done = subprocess.run([sys.executable, "-c", code, str(state / "deploy-status.json")], capture_output=True, text=True,
                                  cwd=Path(__file__).resolve().parent.parent, env={**os.environ, **volume_files.for_children(state)})
            self.assertEqual(done.returncode, 0, done.stderr)
        self.assertOutsideUntouched()
        self.assertTrue((real / "deploy-status.json").is_file(), "an operator's own link is still followed")


    def test_a_link_put_there_later_never_becomes_the_operators(self):
        volume_files.volume_of(self.state)
        self.swap(self.state)
        relay.RelayResponder(self.state, self.base / "agent", None)
        self.assertEqual(volume_files.for_children(self.state), {volume_files.STATE_VARIABLE: str(self.state)})
        self.assertFalse(volume_files.roots._LINKED)


    def test_a_command_from_the_control_plane_is_told_too(self):
        from tests.test_agent import agent_args
        from composer.agent import ComposerAgent

        args = agent_args(self.base / "own")
        args.trigger_file, args.bridge_dir = str(self.state / "image-update-request.json"), None
        agent = ComposerAgent(args)
        self.swap(self.state)
        self.assertEqual(agent._child_env("one")[volume_files.STATE_VARIABLE], str(self.state))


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

    def test_a_folder_the_app_put_there_is_not_taken_for_composers(self):
        """One this process made for something else, writable for the app, with a file of its own as the marker."""
        made = self.state / "relay"
        made.mkdir()
        made.chmod(0o775)
        (made / maintenance_page.CUSTOM_MARKER).write_text("{}")
        (made / "index.html").write_text("<p>theirs</p>")
        (made / ("x" * 250)).touch()
        self.served.parent.mkdir()
        made.rename(self.served)
        self.publish()
        self.assertEqual((self.served / "index.html").read_bytes(), (maintenance_page.BUNDLE / "index.html").read_bytes())
        self.assertFalse((self.served / ("x" * 250)).exists())
        (self.served / ("y" * 250)).touch()
        self.publish()
        self.assertFalse((self.served / ("y" * 250)).exists())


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

    def ended(self, call):
        """What ``call`` returns, or a failure when it waits for ever."""
        got = []
        waiting = threading.Thread(target=lambda: got.append(call()), daemon=True)
        waiting.start()
        waiting.join(10)
        self.assertTrue(got, "it waits for ever")
        return got[0]

    def test_the_version_gate_never_waits_for_the_active_version(self):
        from composer.launcher import DockerComposeLauncher

        launcher = DockerComposeLauncher()
        launcher.active_version_file = str(self.state / "active.json")
        for plant in (os.mkfifo, lambda path: path.write_text("[" * 60000), lambda path: path.symlink_to("/dev/zero")):
            with self.subTest(plant):
                path = self.state / "active.json"
                if os.path.lexists(path):
                    path.rename(self.state / os.urandom(3).hex())
                plant(path)
                self.assertIsNone(self.ended(launcher.read_active_version))
                self.assertTrue(launcher.active_version_file_present())

    def script(self, script, *args):
        return self.ended(lambda: subprocess.run([sys.executable, "-I", "-c", script, *map(str, args)], capture_output=True, text=True, timeout=9))

    def test_the_guards_scripts_never_wait_and_say_what_can_be_read(self):
        from composer.downgrade_guard import MIGRATIONS_SCRIPT, RUNTIME_STATE_SCRIPT, RUNTIME_WRITE_SCRIPT

        manifest = {"version": "1.8.0", "migrations": {"rollback_compatible": True}, "requires": {"baked_image": ">=1.7.0"}}
        for version in ("1.8.0", "1.8.1"):
            (self.root / "releases" / version / "dlux" / "migrations").mkdir(parents=True)
            (self.root / "releases" / version / "dlux" / "migrations" / "__init__.py").touch()
        (self.root / "releases" / "1.8.0" / "dlux" / "release-manifest.json").write_text(json.dumps(manifest))
        os.mkfifo(self.root / "releases" / "1.8.1" / "dlux" / "release-manifest.json")
        os.mkfifo(self.root / "releases" / "1.8.0" / "dlux" / "migrations" / "0001_initial.py")
        os.mkfifo(self.state / "secrets-key.json")
        (self.state / "active.json").write_text(json.dumps({"source": "volume", "version": "1.8.0"}))
        written = self.script(RUNTIME_WRITE_SCRIPT, self.root, json.dumps({"app": "2.0", "dlux": "1.8.0"}))
        self.assertEqual((written.returncode, written.stderr), (0, ""))
        self.assertEqual((self.state / "composer-deployed.json").stat().st_mode & 0o777, 0o664)
        said = json.loads(self.script(RUNTIME_STATE_SCRIPT, self.root).stdout)
        self.assertEqual((said["active"], said["floor"], said["record"]), ("1.8.0", "1.7.0", {"app": "2.0", "dlux": "1.8.0"}))
        self.assertEqual(said["manifests"], {"releases/1.8.0": {"version": "1.8.0", "rollback_compatible": True}})
        [group] = json.loads(self.script(MIGRATIONS_SCRIPT, "--only", self.root / "releases" / "1.8.0").stdout)["groups"]
        self.assertEqual((group["known"], group["manifest"]["version"]), ({"dlux": ["0001_initial"]}, "1.8.0"))


    def test_the_guard_reads_every_release_with_few_open_files(self):
        """A manifest it did not read is a release the guard does not know."""
        from composer.downgrade_guard import RUNTIME_STATE_SCRIPT

        kept = [f"releases/1.8.{number}" for number in range(40)] + ["failed/1.9.0"]
        for name in kept:
            (self.root / name / "dlux").mkdir(parents=True)
            # One damaged manifest must not take the others with it.
            (self.root / name / "dlux" / "release-manifest.json").write_text('{"migrations": "x"}' if name.endswith(".3") else "{}")
        for number in range(40):
            (self.root / "releases" / f"1.0.{number}" / "dlux" / "release-manifest.json").mkdir(parents=True)
        done = subprocess.run(["sh", "-c", 'ulimit -n 32; exec "$@"', "sh", sys.executable, "-I", "-c", RUNTIME_STATE_SCRIPT, str(self.root)],
                              capture_output=True, text=True, timeout=20)
        self.assertEqual(sorted(json.loads(done.stdout)["manifests"]), sorted(kept), done.stderr)


class GrantTests(_Volume):
    @unittest.skipUnless(hasattr(os, "O_PATH"), "the grant runs in a Linux container")
    def test_the_file_that_was_looked_at_is_the_one_that_is_changed(self):
        entry = self.state / "file"
        entry.touch(mode=0o600)
        seen = os.lstat(entry)
        folder = volume_files.reach(self.state)
        self.addCleanup(os.close, folder)
        app_permissions.data_walk._grant(folder, "file", seen, None, 0o640)
        self.assertEqual(entry.stat().st_mode & 0o777, 0o640)
        for plant in (lambda: entry.symlink_to(self.outside / "credentials.json"), lambda: entry.touch(mode=0o600)):
            entry.rename(self.state / os.urandom(3).hex())
            plant()
            with self.assertRaises(OSError):
                app_permissions.data_walk._grant(folder, "file", seen, None, 0o666)
        self.assertOutsideUntouched()

    def tree(self):
        app = self.root / "state" / "app"
        app.mkdir()
        for name in ("a", "b"):
            (app / name).touch(mode=0o600)
        return {"path": str(self.root), "label": "volume", "role": "runtime", "read_only": False, "kind": "volume"}

    def rows(self):
        info = os.stat(self.state / "app" / "a")
        return [["volume", "state/app/a", f"{info.st_uid}:{info.st_gid}", "0600", str(info.st_gid), f"{info.st_mode & 0o7777:04o}"]]

    def test_the_walk_lists_everything_once_and_never_follows_a_link(self):
        self.tree()
        (self.state / "elsewhere").symlink_to(self.outside)
        found = {path: name for path, _st, _folder, name in app_permissions.data_walk.walk(str(self.root))}
        self.assertEqual(sorted(found), [".", "state", "state/app", "state/app/a", "state/app/b", "state/elsewhere"])
        self.assertEqual([path for path, *_ in app_permissions.data_walk.walk(str(self.root), 1)], [".", "state"])
        self.assertEqual([path for path, *_ in app_permissions.data_walk.walk(str(self.state / "app" / "a"))], ["."])

    def test_a_grant_stays_in_the_folder_it_listed(self):
        spec = self.tree()
        (self.outside / "a").touch(mode=0o600)
        before = self.listed(self.outside)
        grant = app_permissions.data_walk._grant

        def swapped(folder, name, *args):
            if name == "a" and not (self.state / "app").is_symlink():
                self.swap(self.state / "app")
            return grant(folder, name, *args)

        with patch.object(app_permissions.data_walk, "_grant", swapped):
            app_permissions.process_target(spec, apply=True, uid=os.geteuid() + 1, gid=os.getegid(), depth=None)
        self.assertEqual(self.listed(self.outside), before)

    def test_a_revert_never_reaches_through_a_link(self):
        spec = self.tree()
        (self.state / "app" / "a").chmod(0o640)
        rows = self.rows()
        (self.outside / "a").touch()
        (self.outside / "a").chmod(0o640)
        before = self.listed(self.outside)
        self.swap(self.state / "app")
        self.assertEqual(app_permissions.revert_target(spec, rows)["skipped"], 1)
        self.assertEqual(self.listed(self.outside), before)
        (self.state / "app").unlink()
        next(self.state.glob("app-taken-*")).rename(self.state / "app")
        self.assertEqual(app_permissions.revert_target(spec, rows)["reverted"], 1)
        self.assertEqual((self.state / "app" / "a").stat().st_mode & 0o777, 0o600)
        for relative in ("../outside/a", "state/../../outside/a", "/etc/passwd"):
            self.assertEqual(app_permissions.revert_target(spec, [[*rows[0][:1], relative, *rows[0][2:]]])["skipped"], 1)


if __name__ == "__main__":
    unittest.main()
