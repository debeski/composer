"""Regression tests for the `check` / `check --fix` findings of the 2026-11-25 break-it run.

An old Decrees stack went from stack schema 3 and DjangoLux 1.15.1 to schema 5 and
1.16.6b1, then was attacked. Each class names the finding it pins
(``pkg-django-lux/main/.xclude/validation/staging-migration-breakit-2026-11-25/FINDINGS.md``).
"""

import contextlib
import errno
import io
import json
import os
import shutil
import socket
import stat
import subprocess
import sys
import tempfile
import time
import unittest
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import importlib

from composer import stack_schema
from composer import dlux_release_source as release_source
from composer import worker_migration as wm
from composer.checkup import FAIL, OK, WARN
from composer.launcher import DockerComposeLauncher

FIXTURES = Path(__file__).resolve().parent / "fixtures"
SCHEMA_4 = FIXTURES / "schema-4"
DLUX_MAIN = Path(
    os.environ.get("DLUX_CHECKOUT") or Path(__file__).resolve().parents[3] / "pkg-django-lux" / "main"
)


class _Lazy:
    """A composer module imported on first use, so each test fails on its own before the fix."""

    def __init__(self, name):
        self._name = name

    def __getattr__(self, attribute):
        return getattr(importlib.import_module(f"composer.{self._name}"), attribute)


check_lock = _Lazy("check_lock")
dlux_upgrade_path = _Lazy("dlux_upgrade_path")
stack_layout = _Lazy("stack_layout")

# Decrees' and CRM gov's compose.yml: a header comment above the value DjangoLux reads.
HALF_RESTAMPED = '# dlux stack schema 5\n\nx-environment: &de\n  DLUX_STACK_SCHEMA: "3"\n'


@contextmanager
def _in(directory):
    previous = os.getcwd()
    os.chdir(directory)
    try:
        yield
    finally:
        os.chdir(previous)


class _Project(unittest.TestCase):
    def setUp(self):
        holder = tempfile.TemporaryDirectory()
        self.addCleanup(holder.cleanup)
        self.root = Path(holder.name).resolve()

    def write(self, name, text, *, crlf=False):
        path = self.root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        data = text.replace("\n", "\r\n") if crlf else text
        path.write_bytes(data.encode("utf-8"))
        return path

    def schema_5_project(self, *, header=None, env="5"):
        """The schema-4 fixture brought to schema 5, with an optional header stamp."""
        shutil.copytree(SCHEMA_4, self.root, dirs_exist_ok=True)
        compose = wm.migrate_compose((self.root / "compose.yml").read_text(encoding="utf-8"))
        compose = compose.replace('DLUX_STACK_SCHEMA: "4"', f'DLUX_STACK_SCHEMA: "{env}"')
        if header is not None:
            compose = f"# dlux stack schema {header}\n" + compose
        (self.root / "compose.yml").write_text(compose, encoding="utf-8")
        for name in ("Dockerfile", "entrypoint.sh", "compose.dev.yml", ".proxy/Caddyfile"):
            path = self.root / name
            path.write_text(stack_schema.restamp(path.read_text(encoding="utf-8"), 5), encoding="utf-8")
        return self.root / "compose.yml"


# --- #2 half restamp -----------------------------------------------------------


class RestampEveryStampTests(unittest.TestCase):
    """#2: restamp() and read_stamp() handled only the first stamp in a file."""

    def test_restamp_rewrites_the_comment_and_the_value(self):
        restamped = stack_schema.restamp(HALF_RESTAMPED, 5)
        self.assertEqual(stack_schema.read_stamps(restamped), [5, 5])
        self.assertIn('DLUX_STACK_SCHEMA: "5"', restamped)

    def test_every_stamp_is_read(self):
        self.assertEqual(stack_schema.read_stamps(HALF_RESTAMPED), [5, 3])

    def test_a_step_restamps_a_file_whose_stamps_a_half_restamp_split(self):
        text = '# dlux stack schema 4\nx:\n  DLUX_STACK_SCHEMA: "3"\n'
        self.assertEqual(stack_schema.read_stamps(stack_schema.restamp_step(text, 4, 5)), [5, 5])

    def test_a_future_step_restamps_every_stamp_too(self):
        text = '# dlux stack schema 5\nx:\n  DLUX_STACK_SCHEMA: "5"\n'
        self.assertEqual(stack_schema.read_stamps(stack_schema.restamp_step(text, 5, 6)), [6, 6])
        self.assertIsNone(stack_schema.restamp_step('# dlux stack schema 7\n', 5, 6))

    def test_the_deployment_schema_is_the_lowest_stamp(self):
        with tempfile.TemporaryDirectory() as root:
            Path(root, "compose.yml").write_text(HALF_RESTAMPED, encoding="utf-8")
            self.assertEqual(stack_schema.deployment_schema(root), 3)


class WorkerStepStampTests(_Project):
    """#2: the 4 -> 5 step left the DLUX_STACK_SCHEMA value under a restamped comment."""

    def test_the_header_and_the_value_both_reach_5(self):
        shutil.copytree(SCHEMA_4, self.root, dirs_exist_ok=True)
        compose = self.root / "compose.yml"
        compose.write_text("# dlux stack schema 4\n" + compose.read_text(encoding="utf-8"), encoding="utf-8")
        _sources, updates, _notes = wm._plan(self.root, ["compose.yml"])
        self.assertEqual(stack_schema.read_stamps(updates[compose.resolve()]), [5, 5])

    def test_a_compose_file_stamped_5_in_a_comment_only_gains_the_value(self):
        compose = self.schema_5_project(header=5)
        compose.write_text(
            compose.read_text(encoding="utf-8").replace('  DLUX_STACK_SCHEMA: "5"\n', ""), encoding="utf-8"
        )
        _sources, updates, _notes = wm._plan(self.root, ["compose.yml"])
        self.assertTrue(stack_schema.has_env_stamp(updates[compose.resolve()]))


class StackSchemaCheckTests(_Project):
    """#2: `stack-schema` read compose.yml's first stamp and called a split file consistent."""

    def _check(self):
        launcher = DockerComposeLauncher()
        launcher.active_compose_files = ["compose.yml"]
        with _in(self.root), patch.object(launcher, "plaintext_env_candidates", return_value=[]):
            return launcher._check_stack_schema()

    def test_a_compose_file_whose_stamps_disagree_fails(self):
        self.schema_5_project(header=5, env="3")
        result = self._check()
        self.assertEqual(result["level"], FAIL)
        self.assertIn("compose.yml says 5 and 3", result["message"])
        self.assertIn("restamp them 5", result["fix"])

    def test_agreeing_stamps_pass(self):
        self.schema_5_project(header=5)
        self.assertEqual(self._check()["level"], OK)


class StampRepairTests(_Project):
    """#2: `check --fix` restamps a split file from the layout the stack really has."""

    def test_the_layout_decides(self):
        compose = self.schema_5_project(header=5, env="3")
        self.assertEqual(stack_layout.layout_schema(self.root, ["compose.yml"])[0], 5)
        updates, notes, schema = stack_layout.plan_repair(self.root, ["compose.yml"])
        self.assertEqual(schema, 5)
        self.assertEqual(stack_schema.read_stamps(updates[compose.resolve()]), [5, 5])
        self.assertEqual(notes, [])

    def test_a_layout_without_worker_is_schema_4(self):
        shutil.copytree(SCHEMA_4, self.root, dirs_exist_ok=True)
        compose = self.root / "compose.yml"
        compose.write_text("# dlux stack schema 5\n" + compose.read_text(encoding="utf-8"), encoding="utf-8")
        updates, _notes, schema = stack_layout.plan_repair(self.root, ["compose.yml"])
        self.assertEqual(schema, 4)
        self.assertEqual(stack_schema.read_stamps(updates[compose.resolve()]), [4, 4])

    def test_a_stamp_newer_than_this_composer_knows_is_left_alone(self):
        self.schema_5_project(header=7, env="5")
        updates, notes, _schema = stack_layout.plan_repair(self.root, ["compose.yml"])
        self.assertEqual(updates, {})
        self.assertIn("newer than 6", notes[0])

    def test_repair_validates_archives_and_writes(self):
        compose = self.schema_5_project(header=5, env="3")
        runs = []

        def runner(args, **_kwargs):
            runs.append(args)
            return SimpleNamespace(returncode=0, stdout=json.dumps({"services": {"web": {}}}), stderr="")

        with patch("composer.stack_layout.shutil.which", return_value="/usr/bin/docker"):
            outcome = stack_layout.repair(str(self.root), ["compose.yml"], command_runner=runner)
        self.assertTrue(outcome["applied"])
        self.assertEqual(stack_schema.read_stamps(compose.read_text(encoding="utf-8")), [5, 5])
        backup = Path(outcome["backup_root"]) / "stack-schema" / "compose.yml"
        self.assertEqual(stack_schema.read_stamps(backup.read_text(encoding="utf-8")), [5, 3])
        self.assertIn("config", runs[0])


# --- #14 line endings, #13 read-only files -------------------------------------


class LineEndingTests(_Project):
    """#14: `check --fix` rewrote a CRLF compose.yml as LF."""

    def test_write_updates_keeps_crlf(self):
        path = self.write("compose.yml", "a: 1\nb: 2\n", crlf=True)
        stack_schema.write_updates(self.root, {path: "a: 1\nb: 3\n"}, self.root / ".xclude" / "backup")
        self.assertEqual(path.read_bytes(), b"a: 1\r\nb: 3\r\n")

    def test_write_updates_keeps_lf(self):
        path = self.write("compose.yml", "a: 1\n")
        stack_schema.write_updates(self.root, {path: "a: 2\n"}, self.root / ".xclude" / "backup")
        self.assertEqual(path.read_bytes(), b"a: 2\n")

    def test_the_resident_block_writer_keeps_crlf(self):
        from composer.agent_installer import _write_compose

        path = self.write("compose.yml", "a: 1\n", crlf=True)
        _write_compose(self.root, path, "a: 2\nb: 1\n")
        self.assertEqual(path.read_bytes(), b"a: 2\r\nb: 1\r\n")

    def test_a_staged_candidate_keeps_crlf(self):
        from composer.stack_cleanup import _stage_candidate

        path = self.write("compose.yml", "a: 1\n", crlf=True)
        candidate = _stage_candidate(path, "a: 2\n")
        self.addCleanup(candidate.unlink)
        self.assertEqual(candidate.read_bytes(), b"a: 2\r\n")


@unittest.skipIf(hasattr(os, "geteuid") and os.geteuid() == 0, "root writes read-only files")
class ReadOnlyFileTests(_Project):
    """#13: a read-only proxy file failed the fix with a raw '[Errno 13] Permission denied'."""

    def test_the_message_names_the_file_and_the_fix_and_nothing_is_changed(self):
        caddyfile = self.write(".proxy/Caddyfile", ":80 {\n}\n")
        compose = self.write("compose.yml", "a: 1\n")
        caddyfile.chmod(0o444)
        self.addCleanup(caddyfile.chmod, 0o644)
        backup = self.root / ".xclude" / "backup"
        with self.assertRaises(OSError) as raised:
            stack_schema.write_updates(self.root, {compose: "a: 2\n", caddyfile: ":81 {\n}\n"}, backup)
        message = str(raised.exception)
        self.assertNotIn("Errno", message)
        self.assertIn(".proxy/Caddyfile", message)
        self.assertIn("chmod u+w", message)
        self.assertEqual(compose.read_text(encoding="utf-8"), "a: 1\n")
        self.assertFalse(backup.exists())


# --- #5 and #4: the task worker and services that keep restarting ---------------


def _ps(*rows):
    return "\n".join(json.dumps(row) for row in rows)


class ServiceStateTests(unittest.TestCase):
    """#4: celery crash-looped for good and `check` never said so."""

    def setUp(self):
        self.launcher = DockerComposeLauncher()
        self.launcher.services = ["web", "worker", "celery"]
        self.launcher._celery_probe_cache = ""

    def _states(self, ps, inspect, logs=""):
        def compose(args, timeout=None):
            if args[0] == "ps":
                return True, ps, ""
            if args[0] == "logs":
                return True, logs, ""
            return False, "", ""

        with (
            patch.object(self.launcher, "run_docker_compose", side_effect=compose),
            patch.object(self.launcher, "run_command", return_value=(True, inspect, "")),
        ):
            return self.launcher._check_service_states()

    def test_a_restarting_service_fails_with_its_last_error(self):
        now = datetime.now(timezone.utc).isoformat()
        result = self._states(
            _ps({"Service": "web", "Name": "p-web-1", "ID": "aaa", "State": "running", "Health": "healthy"},
                {"Service": "celery", "Name": "p-celery-1", "ID": "bbb", "State": "restarting"}),
            f"aaa111|/p-web-1|0|false|{now}\nbbb222|/p-celery-1|57|true|{now}",
            logs="celery-1  | ModuleNotFoundError: No module named 'celery'\n",
        )
        self.assertEqual(result["level"], FAIL)
        self.assertIn("celery keeps restarting (57 restart(s))", result["message"])
        self.assertIn("No module named 'celery'", result["message"])
        self.assertNotIn("web", result["message"])

    def test_a_loop_caught_between_restarts_counts(self):
        recent = (datetime.now(timezone.utc) - timedelta(seconds=10)).isoformat()
        long_ago = (datetime.now(timezone.utc) - timedelta(hours=3)).isoformat()
        looping = {"state": "running", "restarts": 9, "started_at": recent}
        settled = {"state": "running", "restarts": 9, "started_at": long_ago}
        self.assertTrue(DockerComposeLauncher._crash_looping(looping))
        self.assertFalse(DockerComposeLauncher._crash_looping(settled))

    def test_a_loop_is_seen_whatever_digits_docker_prints(self):
        # Docker drops the trailing zeros of StartedAt.
        now = datetime(2026, 12, 25, 12, 0, 30, tzinfo=timezone.utc)
        for digits in range(10):
            started = "2026-12-25T12:00:00" + ("." + "123456789"[:digits] if digits else "") + "Z"
            entry = {"state": "running", "restarts": 9, "started_at": started}
            with self.subTest(started):
                self.assertTrue(DockerComposeLauncher._crash_looping(entry, now=now))

    def test_a_healthy_stack_passes(self):
        now = datetime.now(timezone.utc).isoformat()
        result = self._states(
            _ps({"Service": "web", "Name": "p-web-1", "ID": "aaa", "State": "running", "Health": "healthy"},
                {"Service": "worker", "Name": "p-worker-1", "ID": "ccc", "State": "running"}),
            f"aaa111|/p-web-1|0|false|{now}\nccc333|/p-worker-1|0|false|{now}",
        )
        self.assertEqual(result["level"], OK)

    def test_a_worker_that_never_started_fails_while_the_stack_runs(self):
        # R2-065: its pre_start exited 78, so worker stayed Created and no task ever ran.
        now = datetime.now(timezone.utc).isoformat()
        result = self._states(
            _ps({"Service": "web", "Name": "p-web-1", "ID": "aaa", "State": "running", "Health": "healthy"},
                {"Service": "worker", "Name": "p-worker-1", "ID": "ccc", "State": "created"}),
            f"aaa111|/p-web-1|0|false|{now}\nccc333|/p-worker-1|0|false|",
        )
        self.assertEqual(result["level"], FAIL)
        self.assertIn("worker never started, so DjangoLux's queued tasks", result["message"])
        from composer import guidance

        self.assertEqual(guidance.next_command(result), "./start.sh logs worker")

    def test_an_exited_worker_names_its_exit_code(self):
        now = datetime.now(timezone.utc).isoformat()
        result = self._states(
            _ps({"Service": "web", "Name": "p-web-1", "ID": "aaa", "State": "running"},
                {"Service": "worker", "Name": "p-worker-1", "ID": "ccc", "State": "exited", "ExitCode": 78}),
            f"aaa111|/p-web-1|0|false|{now}\nccc333|/p-worker-1|0|false|",
        )
        self.assertEqual(result["level"], FAIL)
        self.assertIn("worker has stopped (exit 78)", result["message"])

    def test_a_stopped_executor_warns(self):
        # R2-082: services said "7 running" and versions "executor version unavailable".
        now = datetime.now(timezone.utc).isoformat()
        self.launcher.services = ["web", "worker", "composer-agent", "composer-executor"]
        result = self._states(
            _ps({"Service": "web", "Name": "p-web-1", "ID": "aaa", "State": "running"},
                {"Service": "worker", "Name": "p-worker-1", "ID": "ccc", "State": "running"},
                {"Service": "composer-agent", "Name": "p-agent-1", "ID": "ddd", "State": "running"},
                {"Service": "composer-executor", "Name": "p-ex-1", "ID": "eee", "State": "exited", "ExitCode": 137}),
            f"aaa111|/p-web-1|0|false|{now}\nccc333|/p-worker-1|0|false|{now}\nddd|/p-agent-1|0|false|{now}"
            f"\neee|/p-ex-1|0|false|",
        )
        self.assertEqual(result["level"], WARN)
        self.assertIn("composer-executor is not running (stopped, exit 137)", result["message"])
        self.assertIn("'./start.sh'", result["fix"])

    def test_a_stopped_stack_is_not_a_finding(self):
        result = self._states(
            _ps({"Service": "web", "Name": "p-web-1", "ID": "aaa", "State": "exited", "ExitCode": 0},
                {"Service": "worker", "Name": "p-worker-1", "ID": "ccc", "State": "exited", "ExitCode": 0}),
            "aaa111|/p-web-1|0|false|\nccc333|/p-worker-1|0|false|",
        )
        self.assertEqual(result["level"], OK)


class CeleryProbeTests(unittest.TestCase):
    """#4: a project image without Celery is detected, so `--fix` can offer to remove celery."""

    def _probe(self, output, command=None, dlux_1_18=True):
        launcher = DockerComposeLauncher()
        launcher._stack_on_dlux = lambda floor: dlux_1_18
        launcher.services = ["web", "worker", "celery"]
        config = {"services": {"celery": {"command": command or [
            "python", "-m", "dlux.updater.supervisor", "--", "python", "-m", "celery", "-A", "config", "worker"]}}}
        config["services"]["celery"]["image"] = "registry.example/demo:2.2"
        with (
            patch.object(launcher, "compose_config_json", return_value=config),
            patch.object(launcher, "run_command", return_value=(True, output, "")) as run,
        ):
            reason = launcher._celery_unusable()
            check = launcher._check_celery()
        return reason, check, run.call_args.args[0]

    def test_no_celery_in_the_image(self):
        reason, check, args = self._probe('{"celery": false, "app": null}')
        self.assertIn("no Celery", reason)
        self.assertEqual(check["level"], WARN)
        self.assertIn("check --fix", check["fix"])
        self.assertEqual(args[-1], "config")
        self.assertEqual(args[:4], ["docker", "run", "--rm", "--pull"])
        self.assertIn("none", args)
        self.assertIn("registry.example/demo:2.2", args)

    def test_no_such_app(self):
        reason, _check, _args = self._probe('{"celery": true, "app": false}')
        self.assertIn("no Celery app 'config'", reason)

    def test_a_working_celery_is_left_in_place_with_a_warning(self):
        reason, check, _args = self._probe('{"celery": true, "app": true}')
        self.assertEqual(reason, "")
        self.assertEqual(check["level"], WARN)
        self.assertIn("no longer supports Celery", check["message"])
        self.assertNotIn("check --fix", check["fix"])
        self.assertIn("by hand", check["manual"])

    def test_a_working_celery_is_not_reported_before_dlux_1_18(self):
        reason, check, _args = self._probe('{"celery": true, "app": true}', dlux_1_18=False)
        self.assertEqual(reason, "")
        self.assertIsNone(check)

    def test_the_probe_reads_every_form_of_the_app_celery_accepts(self):
        with tempfile.TemporaryDirectory() as folder:
            for name, text in (
                ("celery.py", ""),
                ("proj/__init__.py", ""),
                ("proj/celery.py", "app = object()\n"),
                ("strict/__init__.py", ""),
                ("strict/celery.py", "raise RuntimeError('no settings here')\n"),
                ("shop/__init__.py", "queue = object()\n"),
            ):
                path = Path(folder, name)
                path.parent.mkdir(exist_ok=True)
                path.write_text(text, encoding="utf-8")
            found = {}
            for app in ("proj", "proj.celery", "proj.celery:app", "proj.celery.app", "strict.celery.app", "shop.queue",
                        "shop.celery", "shop.celery.app", "gone", "gone.celery", "gone.celery.app"):
                run = subprocess.run([sys.executable, "-B", "-c", DockerComposeLauncher.CELERY_PROBE, app],
                                     cwd=folder, capture_output=True, text=True, check=True)
                found[app] = json.loads(run.stdout)["app"]
        self.assertEqual([app for app, there in found.items() if not there],
                         ["shop.celery", "shop.celery.app", "gone", "gone.celery", "gone.celery.app"])


class CeleryRemovalTests(_Project):
    """#4: `--fix` removes celery once worker exists and the image cannot run it."""

    def test_the_block_and_its_restart_entry_go(self):
        compose = self.schema_5_project()
        updated = wm.without_celery(compose.read_text(encoding="utf-8"))
        self.assertNotIn("\n  celery:\n", updated)
        self.assertIn("\n  worker:\n", updated)
        self.assertNotIn(",celery", updated)
        self.assertIn('COMPOSER_AGENT_RESTART_SERVICES: "web,worker,smtp-relay,caddy,ocr"', updated)

    def test_retire_validates_removes_the_container_then_writes(self):
        compose = self.schema_5_project()
        dev = self.root / "compose.dev.yml"
        calls = []

        def runner(args, **_kwargs):
            calls.append(list(args))
            if "config" in args:
                files = [args[index + 1] for index, arg in enumerate(args) if arg == "-f"]
                services = wm._services(Path(files[0]).read_text(encoding="utf-8"))
                return SimpleNamespace(returncode=0, stdout=json.dumps({"services": {s: {} for s in services}}), stderr="")
            return SimpleNamespace(returncode=0, stdout="", stderr="")

        with patch("composer.worker_migration.celery_removal.shutil.which", return_value="/usr/bin/docker"):
            outcome = wm.retire_celery(str(self.root), ["compose.yml"], command_runner=runner)
        self.assertTrue(outcome["applied"])
        self.assertEqual(outcome["files"], ["compose.dev.yml", "compose.yml"])
        self.assertNotIn("celery", wm._services(compose.read_text(encoding="utf-8")))
        self.assertNotIn("celery", wm._services(dev.read_text(encoding="utf-8")))
        self.assertEqual(calls[-1][-4:], ["rm", "-s", "-f", "celery"])
        self.assertTrue((Path(outcome["backup_root"]) / "celery-removal" / "compose.yml").is_file())

    def test_a_development_celery_override_moves_to_worker(self):
        self.schema_5_project()
        dev = self.root / "compose.dev.yml"
        dev.write_text(
            "services:\n  web:\n    platform: linux/amd64\n  celery:\n    platform: linux/amd64\n",
            encoding="utf-8",
        )
        _sources, updates = wm._celery_plan(self.root, ["compose.yml"])
        services = wm._services(updates[dev.resolve()])
        self.assertEqual(services, {"web", "worker"})
        self.assertIn("  worker:\n    platform: linux/amd64\n", updates[dev.resolve()])

    def test_a_stack_without_worker_keeps_celery(self):
        shutil.copytree(SCHEMA_4, self.root, dirs_exist_ok=True)
        self.assertEqual(wm.celery_removal_preview(str(self.root), ["compose.yml"])["files"], [])


# --- #9 one check --fix at a time -------------------------------------------------


class CheckFixLockTests(_Project):
    """#9: nothing stopped a second `check --fix`, and a killed run went unnoticed."""

    def test_a_second_run_is_refused_with_who_holds_it(self):
        with check_lock.hold(self.root):
            with self.assertRaises(check_lock.CheckFixLockError) as raised:
                with check_lock.hold(self.root):
                    pass
        message = str(raised.exception)
        self.assertIn("Another Composer operation is running for this project", message)
        self.assertIn(f"pid {os.getpid()}", message)
        self.assertIn("nothing was changed", message)

    def test_a_finished_run_leaves_no_record(self):
        with check_lock.hold(self.root) as previous:
            self.assertIsNone(previous)
        self.assertEqual((self.root / check_lock.LOCK_PATH).read_bytes(), b"")
        with check_lock.hold(self.root) as previous:
            self.assertIsNone(previous)

    def test_a_killed_run_is_reported_by_the_next(self):
        lock = self.root / check_lock.LOCK_PATH
        lock.parent.mkdir(parents=True)
        lock.write_text(json.dumps({"pid": 999999, "host": "gone", "started": 1764056000}))
        with check_lock.hold(self.root) as previous:
            self.assertEqual(previous["pid"], 999999)

    def test_without_flock_a_dead_holder_on_this_host_is_stale(self):
        lock = self.root / check_lock.LOCK_PATH
        lock.parent.mkdir(parents=True)
        unsupported = OSError(errno.ENOLCK, "No locks available")
        now = 1764056000.0
        lock.write_text(json.dumps({"pid": 999999, "host": socket.gethostname(), "started": now}))
        with patch("composer.check_lock._lock", side_effect=unsupported), \
                patch("composer.check_lock._alive", return_value=False):
            with check_lock.hold(self.root, clock=lambda: now + 5) as previous:
                self.assertEqual(previous["pid"], 999999)
        lock.write_text(json.dumps({"pid": os.getpid(), "host": socket.gethostname(), "started": now}))
        with patch("composer.check_lock._lock", side_effect=unsupported):
            with self.assertRaises(check_lock.CheckFixLockError):
                with check_lock.hold(self.root, clock=lambda: now + 5):
                    pass

    def test_check_fix_refuses_while_another_holds_the_lock(self):
        launcher = DockerComposeLauncher()
        args = SimpleNamespace(fix=True)
        with _in(self.root), check_lock.hold("."):
            with patch.object(launcher, "_collect_checkup") as collect:
                results, fixed = launcher.collect_checkup(args)
        collect.assert_not_called()
        self.assertEqual([(r["level"], r["name"]) for r in results], [(FAIL, "check-fix")])
        self.assertEqual(fixed, [])

    def test_a_channel_switch_is_refused_while_another_operation_runs(self):
        for flags in ({"beta": True}, {"stable": True}):
            launcher = DockerComposeLauncher()
            with self.subTest(flags=flags), _in(self.root), check_lock.hold(".", command="composer update"), \
                    patch.object(launcher, "_collect_checkup") as collect:
                results, fixed = launcher.collect_checkup(SimpleNamespace(fix=False, **flags))
            collect.assert_not_called()
            self.assertEqual([(r["level"], r["name"]) for r in results], [(FAIL, "composer-channel-switch")])
            self.assertIn("'composer update'", results[0]["message"])
            self.assertEqual(fixed, [])

    def test_a_channel_switch_holds_the_lock_and_reports_an_interrupted_run(self):
        launcher = DockerComposeLauncher()
        lock = self.root / check_lock.LOCK_PATH
        lock.parent.mkdir(parents=True)
        lock.write_text(json.dumps({"pid": 4242, "host": "abc", "command": "composer update", "started": 1764056000}))
        held = []

        def collect(args):
            held.append(json.loads(lock.read_text())["command"])
            with self.assertRaises(check_lock.CheckFixLockError):
                with check_lock.hold("."):
                    pass
            return [], []

        with _in(self.root), patch.object(launcher, "_collect_checkup", side_effect=collect):
            _results, fixed = launcher.collect_checkup(SimpleNamespace(fix=False, beta=True))
            launcher.collect_checkup(SimpleNamespace(fix=True, beta=True))
        self.assertEqual(held, ["check --beta", "check --fix"])
        self.assertEqual(fixed[0]["name"], "check-fix")
        self.assertIn("The previous operation ('composer update'", fixed[0]["message"])

    def test_a_plain_check_runs_beside_another_operation(self):
        launcher = DockerComposeLauncher()
        with _in(self.root), check_lock.hold("."), \
                patch.object(launcher, "_collect_checkup", return_value=(["read"], [])):
            self.assertEqual(launcher.collect_checkup(SimpleNamespace(fix=False)), (["read"], []))

    def test_a_disk_that_stops_a_channel_switch_names_that_command(self):
        launcher = DockerComposeLauncher()
        full = OSError(errno.ENOSPC, "No space left on device")
        with _in(self.root), patch.object(launcher, "_collect_checkup", side_effect=[full, ([], [])]):
            _results, fixed = launcher.collect_checkup(SimpleNamespace(fix=False, beta=True, stable=False))
        self.assertEqual(fixed[0]["level"], FAIL)
        self.assertIn("'./start.sh check --beta' again", fixed[0]["fix"])

    def test_check_fix_reports_an_interrupted_run(self):
        launcher = DockerComposeLauncher()
        lock = self.root / check_lock.LOCK_PATH
        lock.parent.mkdir(parents=True)
        lock.write_text(json.dumps({"pid": 4242, "host": "abc", "started": 1764056000}))
        with _in(self.root), patch.object(launcher, "_collect_checkup", return_value=([], [])):
            _results, fixed = launcher.collect_checkup(SimpleNamespace(fix=True))
        self.assertEqual(fixed[0]["name"], "check-fix")
        self.assertIn("pid 4242", fixed[0]["message"])


class DevOverrideStampTests(_Project):
    """C-21: compose.dev.yml kept its old stamp and check pointed at a document for ever."""

    def setUp(self):
        super().setUp()
        self.write("compose.yml", "name: demo\nx-environment: &e\n  DLUX_STACK_SCHEMA: \"6\"\nservices:\n  web:\n    image: x\n"
                                  "  worker:\n    image: x\n")

    def finding(self):
        launcher = DockerComposeLauncher()
        launcher.active_compose_files = ["compose.yml"]
        with _in(self.root):
            return launcher._check_stack_schema()

    def test_a_schema_from_a_newer_composer_is_not_to_be_lowered(self):
        path = self.root / "compose.yml"
        path.write_text(path.read_text(encoding="utf-8").replace('"6"', '"7"'), encoding="utf-8")
        found = self.finding()
        self.assertEqual(found["level"], FAIL)
        self.assertIn("update self", found["fix"])
        self.assertNotIn("Set it by hand", found["fix"])

    def dev(self, service):
        self.write("compose.dev.yml", f"# dev\n# dlux stack schema 4\nservices:\n  {service}:\n    build: .\n")

    def test_a_dev_file_that_only_lags_is_restamped(self):
        self.dev("worker")
        self.assertIn("check --fix' to restamp it", self.finding()["fix"])
        updates, _notes, schema = stack_layout.plan_repair(self.root, ["compose.yml"])
        self.assertEqual((schema, [path.name for path in updates]), (6, ["compose.dev.yml"]))
        self.assertIn("# dlux stack schema 6\n", next(iter(updates.values())))

    def test_one_that_overrides_celery_names_the_command_and_the_line(self):
        self.dev("celery")
        self.assertEqual(stack_layout.plan_repair(self.root, ["compose.yml"])[0], {})
        found = self.finding()
        self.assertEqual(found["level"], WARN)
        self.assertIn("./start.sh -d check --fix", found["fix"])
        self.assertIn("the 4 in line 2 to 6", found["fix"])


class StoppedFixTests(_Project):
    """C-19, C-20: what a killed run leaves behind, and a disk that takes no more."""

    def arguments(self, **changes):
        return SimpleNamespace(fix=True, files=None, json=True, beta=False, stable=False, **changes)

    def leftover(self, name, age):
        path = self.write(name, "DLUX_KEY=fake\n")
        os.utime(path, (time.time() - age,) * 2)
        return path

    def test_old_copies_are_removed_and_a_running_start_s_is_not(self):
        old = self.leftover(".secrets/..env.composer-ab12.tmp", 3600)
        proxy = self.leftover(".proxy/.Caddyfile.composer-check-ab12.tmp", 3600)
        new = self.leftover(".compose.yml.composer-ab12.tmp", 5)
        other = self.leftover(".notes.tmp", 3600)
        launcher = DockerComposeLauncher()
        with _in(self.root), patch.object(launcher, "_collect_checkup", return_value=([], [])):
            fixed = launcher.collect_checkup(self.arguments())[1]
            self.assertEqual([old.exists(), proxy.exists(), new.exists(), other.exists()], [False, False, True, True])
            self.assertEqual([entry["name"] for entry in fixed], ["fix:leftover-files"])
            self.assertIn(".secrets/..env.composer-ab12.tmp", fixed[0]["message"])
            (self.root / check_lock.LOCK_PATH).write_text(json.dumps({"pid": 4242, "host": "abc", "started": 1.0}))
            launcher.collect_checkup(self.arguments())
        self.assertFalse(new.exists(), "the run before this one was killed")

    def run_json(self, launcher):
        out = io.StringIO()
        with _in(self.root), contextlib.redirect_stdout(out):
            code = launcher.run_checkup(self.arguments())
        return code, json.loads(out.getvalue())

    def test_a_full_disk_is_a_finding_and_the_report_is_still_json(self):
        launcher = DockerComposeLauncher()
        full = OSError(errno.ENOSPC, "No space left on device", ".xclude/x")

        def collect(args):
            if args.fix:
                raise full
            return [{"level": OK, "name": "docker", "message": "", "fix": ""}], []

        with patch.object(launcher, "_collect_checkup", side_effect=collect):
            code, report = self.run_json(launcher)
        self.assertEqual((code, report["results"][0]["name"]), (1, "docker"))
        self.assertIn("No space left on device (.xclude/x)", report["fixes"][0]["message"])
        with patch.object(launcher, "_collect_checkup", side_effect=full):
            code, report = self.run_json(launcher)
        self.assertEqual((code, report["results"][0]["level"]), (1, FAIL))

    def test_a_repair_the_disk_stops_keeps_what_was_done_and_restarts_nothing(self):
        launcher = DockerComposeLauncher()
        launcher._fix_confirmed = True
        done = {"level": OK, "name": "fix:one", "message": ""}

        def apply(_args, _results, plan):
            plan["fixes"].append(done)
            raise PermissionError(errno.EACCES, "Permission denied", ".xclude")

        plan = {"fixes": [], "refused": False, "pending": True}
        with patch.object(launcher, "_fix_plan", return_value=plan), patch.object(launcher, "_apply_fixes", side_effect=apply):
            fixes = launcher._maybe_fix(self.arguments(), [])
        self.assertEqual([entry["name"] for entry in fixes], ["fix:one", "check-fix"])
        self.assertFalse(launcher._fix_confirmed)


# --- #12 a missing secrets file ---------------------------------------------------


class MissingSecretsTests(_Project):
    """#12: a missing secrets file was a WARN, so a deploy would run on compose defaults."""

    def _check(self, environ):
        launcher = DockerComposeLauncher()
        launcher.services = ["web"]
        launcher.active_compose_files = [str(self.root / "compose.yml")]
        with (
            patch.object(launcher, "plaintext_env_candidates", return_value=[]),
            patch.object(launcher, "inherited_secret_keys", return_value=[]),
            patch.dict(os.environ, environ, clear=True),
        ):
            return launcher._check_secrets()

    def test_compose_reading_the_files_values_fails(self):
        self.write("compose.yml", (
            "services:\n  web:\n    environment:\n"
            "      DJANGO_SECRET_KEY: ${DJANGO_SECRET_KEY:-local_secret}\n"
            "      POSTGRES_PASSWORD: ${POSTGRES_PASSWORD:-admin_pass}\n"
            "      TIME_ZONE: ${TIME_ZONE:-UTC}\n"
        ))
        result = self._check({})
        self.assertEqual(result["level"], FAIL)
        self.assertIn("DJANGO_SECRET_KEY, POSTGRES_PASSWORD, TIME_ZONE", result["message"])

    def test_values_from_the_environment_keep_it_a_warning(self):
        self.write("compose.yml", "services:\n  web:\n    environment:\n      A: ${DJANGO_SECRET_KEY:-x}\n")
        self.assertEqual(self._check({"DJANGO_SECRET_KEY": "from-ci"})["level"], WARN)

    @unittest.skipUnless((DLUX_MAIN / "dlux/scaffold/templates/project/.secrets/.env.tmpl").is_file(),
                         "needs the DjangoLux checkout")
    def test_the_keys_mirror_djangolux_secrets_template(self):
        from composer.secrets_manager import SECRETS_FILE_KEYS

        template = (DLUX_MAIN / "dlux/scaffold/templates/project/.secrets/.env.tmpl").read_text(encoding="utf-8")
        keys = {
            line.split("=", 1)[0].strip() for line in template.splitlines()
            if "=" in line and not line.lstrip().startswith("#")
        }
        self.assertEqual(set(SECRETS_FILE_KEYS), keys)


# --- #1 circular advice -------------------------------------------------------------


def _manifest(version, floor=None, image=None):
    requires = {"stack_schema": f">={floor}"} if floor else {}
    if image:
        requires["baked_image"] = image
    return {
        "schema_version": 2, "version": version, "requires": requires,
        "migrations": {"effect": "additive", "rollback_compatible": True},
        "install": {"inline": "allowed"},
    }


RELEASES = {
    "1.15.1": None, "1.15.3": None, "1.15.4": None, "1.15.5": None,
    "1.16.0": 5, "1.16.3": 5, "1.16.5": 5, "1.16.6b1": 5,
}


class SteppingStoneTests(_Project):
    """#1: both refusals pointed at each other; the way out is worked out from release data."""

    def setUp(self):
        super().setUp()
        self.write("compose.yml", 'x-environment: &de\n  DLUX_STACK_SCHEMA: "3"\n')
        self.probed = []

    def _download(self, candidate, destination, opener=None, **_kwargs):
        self.probed.append(candidate.version)
        Path(destination).parent.mkdir(parents=True, exist_ok=True)
        Path(destination).write_text(candidate.version)
        return Path(destination)

    @contextmanager
    def _index(self, image=None, yanked=()):
        """The PyPI index of RELEASES; ``image`` gives every release that ``baked_image`` floor."""
        index = [
            release_source.ReleaseCandidate(version, f"django_lux-{version}-py3-none-any.whl", "https://x", "0" * 64,
                                            yanked=version in yanked)
            for version in RELEASES
        ]

        def manifest(wheel):
            version = Path(wheel).read_text()
            return _manifest(version, RELEASES[version], image)

        with (
            _in(self.root),
            patch.object(release_source, "fetch_index", return_value=index),
            patch.object(release_source, "download_wheel", side_effect=self._download),
            patch.object(release_source, "read_wheel_manifest", side_effect=manifest),
        ):
            yield

    def _find(self, running, image=None, yanked=(), **kwargs):
        with self._index(image, yanked):
            return dlux_upgrade_path.stone_search.stepping_stone(running, **kwargs)

    def test_the_newest_release_this_stack_takes_inline(self):
        self.assertEqual(self._find("1.15.1", below="1.16.5"), "1.15.5")
        self.assertLessEqual(len(self.probed), len(RELEASES).bit_length() + dlux_upgrade_path.SPARE_PROBES)

    def test_a_long_index_gets_as_many_reads_as_it_needs(self):
        """Six were not enough from 64 releases on, and the operator was told that there is none."""
        releases = {f"1.15.{number}": None if number <= 90 else 5 for number in range(1, 201)}
        for newest_inline in (1, 2, 63, 90, 127, 199):
            with self.subTest(newest_inline=newest_inline), patch.dict(RELEASES, clear=True):
                RELEASES.update({version: None if index < newest_inline else 5 for index, version in enumerate(releases)})
                self.probed = []
                self.assertEqual(self._find("1.15.0"), f"1.15.{newest_inline}")
                self.assertLessEqual(len(self.probed), len(RELEASES).bit_length() + dlux_upgrade_path.SPARE_PROBES)

    def test_reads_that_ran_out_are_not_told_as_none(self):
        with self._index(), self.assertRaises(release_source.ReleaseSourceError):
            dlux_upgrade_path.stone_search.stepping_stone("1.15.1", limit=1)

    def test_a_yanked_release_is_never_the_stone(self):
        found = self._find("1.15.1", below="1.16.5", yanked=["1.15.5"])
        self.assertNotIn(found, (None, "1.15.5"))
        self.assertNotIn("1.15.5", self.probed)

    def test_a_second_check_downloads_no_release_again(self):
        memory = release_source.WheelMemory()
        found = self._find("1.15.1", below="1.16.5", memory=memory)
        probed = len(self.probed)
        self.assertGreater(probed, 0)
        self.assertEqual(self._find("1.15.1", below="1.16.5", memory=memory), found)
        self.assertEqual(len(self.probed), probed)

    def test_nothing_when_the_stack_already_runs_it(self):
        self.assertIsNone(self._find("1.15.5"))

    def test_the_refusal_dlux_release_source_words_is_recognised(self):
        with _in(self.root):
            reason = release_source.normalize_manifest(_manifest("1.16.5", 5), "1.16.5")["stack_schema_reason"]
        refusal = dlux_upgrade_path.parse_refusal(reason)
        self.assertEqual((refusal["version"], refusal["floor"], refusal["stamp"]), ("1.16.5", 5, 3))

    def test_the_update_advice_names_the_stone_and_the_image(self):
        advice = dlux_upgrade_path.update_way_out(
            refused="1.16.5", needed=5, stamp=3, running="1.15.1", stone="1.15.5"
        )
        self.assertIn("'./start.sh dlux update --version 1.15.5'", advice)
        self.assertIn("'./start.sh check --fix' (stack schema 4)", advice)
        self.assertIn("project image on DjangoLux 1.16.0 or later", advice)

    def test_the_image_step_puts_check_fix_where_its_gate_reads_the_image(self):
        """S2: worker is added on the pulled image's DjangoLux; stored files wait for the running one."""
        worker_only = dlux_upgrade_path.update_way_out(
            refused="1.16.5", needed=5, stamp=3, running="1.15.1", stone="1.15.5"
        )
        self.assertIn("rebuild), run './start.sh check --fix' (stack schema 5), then deploy;", worker_only)
        both = dlux_upgrade_path.update_way_out(refused="1.16.5", needed=5, stamp=3, running="1.14.0", stone=None)
        self.assertIn("rebuild), deploy it, then run './start.sh check --fix' (stack schema 5);", both)
        self.assertIn("DjangoLux 1.16.5 then comes with the image", both)

    def test_check_fix_first_only_when_it_can_get_there(self):
        advice = dlux_upgrade_path.update_way_out(refused="1.16.0", needed=4, stamp=3, running="1.15.5", stone=None)
        self.assertTrue(advice.startswith("Run './start.sh check --fix' first"))

    def test_the_update_command_prints_the_way_out(self):
        from composer.dlux_package_cli.availability import stack_schema_way_out

        runtime = SimpleNamespace(
            exists=lambda: True,
            read_active=lambda: {"version": "1.15.1", "source": "volume"},
            quarantined_versions=lambda: [],
        )
        message = ("DjangoLux 1.16.5 needs stack schema 5 (this stack is on 3): run "
                   "'./start.sh check --fix' with Composer 1.10 or later, first.")
        with patch("composer.dlux_upgrade_path.stone_search.stepping_stone", return_value="1.15.5") as stone:
            text = stack_schema_way_out(message, runtime, channel="stable")
        self.assertTrue(text.startswith("DjangoLux 1.16.5 needs stack schema 5 (this stack is on 3)."))
        self.assertIn("--version 1.15.5", text)
        self.assertNotIn("Composer 1.10 or later, first", text)
        self.assertEqual(stone.call_args.kwargs["below"], "1.16.5")

    def test_the_stored_files_check_names_the_stone(self):
        launcher = DockerComposeLauncher()
        exposed = {"files": {".proxy/Caddyfile": "legacy"}, "custom": [], "exposed": True,
                   "rewritable": [".proxy/Caddyfile"], "old": []}
        with (
            _in(self.root),
            patch("composer.media_migration.inspect", return_value=exposed),
            patch.object(launcher, "_running_dlux_version", return_value=(1, 15, 1)),
            patch.object(launcher, "_baked_dlux_release", return_value="1.15.1"),
            patch("composer.dlux_upgrade_path.stone_search.stepping_stone", return_value="1.15.5"),
        ):
            result = launcher._check_media_privacy()
        self.assertEqual(result["level"], FAIL)
        self.assertIn("'./start.sh dlux update --version 1.15.5'", result["fix"])

    def test_no_stone_means_the_image(self):
        advice = dlux_upgrade_path.media_way_out(running=(1, 14, 0), stamp=3, stone=None)
        self.assertIn("put the project image on 1.15.3 or later", advice)

    def test_a_release_the_image_is_too_old_for_is_no_stone(self):
        """E3b: an image baking 1.11.0 cannot take 1.15.5 inline, so the advice is the image."""
        with self._index(image=">=1.15.0b1"):
            found = dlux_upgrade_path.find_stone((1, 11, 0), baked="1.11.0")
        self.assertIsNone(found.stone)
        self.assertEqual((found.held, found.baked), ("1.15.0b1", "1.11.0"))
        self.assertLessEqual(len(self.probed), len(RELEASES).bit_length() + dlux_upgrade_path.SPARE_PROBES)
        advice = dlux_upgrade_path.media_way_out(running=(1, 11, 0), stamp=None, **found._asdict())
        self.assertNotIn("dlux update --version", advice)
        self.assertIn("bakes DjangoLux 1.11.0", advice)
        self.assertIn("need an image on 1.15.0b1 or later", advice)
        self.assertIn("put the project image on 1.15.3 or later", advice)
        update = dlux_upgrade_path.update_way_out(
            refused="1.16.5", needed=5, stamp=None, running="1.11.0", **found._asdict()
        )
        self.assertNotIn("dlux update --version", update)
        self.assertIn("project image on DjangoLux 1.16.0 or later", update)

    def test_an_image_floor_above_the_schema_step_names_the_image_floor(self):
        update = dlux_upgrade_path.update_way_out(
            refused="1.16.5", needed=5, stamp=3, running="1.15.1", stone=None, held="1.16.2", baked="1.15.1"
        )
        self.assertIn("project image on DjangoLux 1.16.2 or later", update)

    def test_an_image_that_meets_the_floor_keeps_the_stone(self):
        with self._index(image=">=1.15.0b1"):
            found = dlux_upgrade_path.find_stone((1, 11, 0), baked="1.15.0")
        self.assertEqual(found, dlux_upgrade_path.Stone("1.15.5", baked="1.15.0"))
        advice = dlux_upgrade_path.media_way_out(running=(1, 15, 0), stamp=3, **found._asdict())
        self.assertTrue(advice.startswith(
            "Run './start.sh dlux update --version 1.15.5' (the newest release this stack takes inline; "
            "stored files need DjangoLux 1.15.3 or later), then"
        ))

    def test_an_unknown_image_keeps_the_stone_but_names_its_floor(self):
        with self._index(image=">=1.15.0b1"):
            found = dlux_upgrade_path.find_stone((1, 11, 0), baked="")
        self.assertEqual((found.stone, found.unverified), ("1.15.5", "1.15.0b1"))
        advice = dlux_upgrade_path.media_way_out(running=(1, 11, 0), stamp=3, **found._asdict())
        self.assertIn("--version 1.15.5'", advice)
        self.assertIn("it needs a project image on DjangoLux 1.15.0b1 or later, which Composer could not check", advice)

    def _panel_reason(self, baked):
        """E3b follow-up: the reason the Operations panel's availability check publishes."""
        from composer.dlux_package_cli import build_availability_payload

        runtime = SimpleNamespace(
            state_dir=Path(self.root), exists=lambda: True,
            read_active=lambda: {"version": "1.11.0", "source": "volume"},
            quarantined_versions=lambda: [], quarantined_reason=lambda _version: None,
        )
        refusal = {"version": "1.16.5", "inline_safe": False, "manifest": {}, "reason": (
            "DjangoLux 1.16.5 needs stack schema 5 (this stack is on 3): run "
            "'./start.sh check --fix' with Composer 1.10 or later, first.")}
        with self._index(image=">=1.15.0b1"), patch.object(release_source, "describe", return_value=refusal):
            return build_availability_payload(runtime=runtime, channel="stable", baked=baked)["reason"]

    def test_the_panel_advises_the_image_on_an_old_image(self):
        reason = self._panel_reason(lambda: "1.11.0")
        self.assertNotIn("dlux update --version", reason)
        self.assertIn("bakes DjangoLux 1.11.0", reason)
        self.assertIn("project image on DjangoLux 1.16.0 or later", reason)

    def test_the_panel_keeps_the_stone_on_an_image_that_meets_the_floor(self):
        reason = self._panel_reason(lambda: "1.15.0")
        self.assertIn("'./start.sh dlux update --version 1.15.5'", reason)
        self.assertNotIn("could not check", reason)

    def test_the_panel_says_an_unread_image_was_not_checked(self):
        def broken():
            raise RuntimeError("docker is gone")

        for baked in (lambda: "", broken, None):
            reason = self._panel_reason(baked)
            self.assertIn("--version 1.15.5'", reason)
            self.assertIn("1.15.0b1 or later, which Composer could not check", reason)

    def test_the_resident_probe_asks_the_executor_for_the_web_image(self):
        from composer import dlux_package_cli as cli

        with (
            patch.dict(os.environ, {"WEB_IMAGE": "acme/app:latest"}),
            patch("composer.executor_client.reads_via_executor", return_value=True),
            patch("composer.dlux_package_cli.image_version.read_baked_dlux", side_effect=AssertionError("the agent ran docker")),
            patch("composer.executor_client.read", return_value={"baked_dlux_version": "1.15.0"}) as read,
        ):
            self.assertEqual(cli.resident_baked_probe()(), "1.15.0")
        read.assert_called_once_with("image_baked_dlux", {"image": "acme/app:latest"})
        with (
            patch.dict(os.environ, {"WEB_IMAGE": "acme/app:latest"}),
            patch("composer.executor_client.reads_via_executor", return_value=True),
            patch("composer.executor_client.read", side_effect=ValueError("composer-executor does not serve this read yet")),
        ):
            self.assertEqual(cli.resident_baked_probe()(), "")

    def test_the_resident_probe_reads_docker_without_an_executor(self):
        from composer import dlux_package_cli as cli

        with (
            patch.dict(os.environ, {"WEB_IMAGE": "acme/app:latest"}),
            patch("composer.executor_client.reads_via_executor", return_value=False),
            patch("composer.dlux_package_cli.image_version.read_baked_dlux", return_value="1.15.0b2") as read,
        ):
            self.assertEqual(cli.resident_baked_probe()(), "1.15.0b2")
        read.assert_called_once_with("acme/app:latest")

    def test_reading_the_baked_dlux_falls_back_to_the_label(self):
        """The agent's read-only socket proxy refuses `docker run`; `image inspect` still answers."""
        from composer import dlux_package_cli as cli

        def docker(argv, **_kwargs):
            if argv[1] == "run":
                return SimpleNamespace(returncode=1, stdout="", stderr="403 Forbidden")
            return SimpleNamespace(returncode=0, stdout='{"org.acme.dlux_baked_version": "1.15.0"}', stderr="")

        with patch("subprocess.run", side_effect=docker) as run:
            self.assertEqual(cli.read_baked_dlux("acme/app:latest"), "1.15.0")
        self.assertIn("--network", run.call_args_list[0].args[0])
        with patch("subprocess.run", side_effect=OSError("no docker")):
            self.assertEqual(cli.read_baked_dlux("acme/app:latest"), "")

    def test_the_stored_files_check_and_fix_advise_the_image_on_an_old_image(self):
        from composer import guidance

        launcher = DockerComposeLauncher()
        exposed = {"files": {".proxy/Caddyfile": "legacy"}, "custom": [], "exposed": True,
                   "rewritable": [".proxy/Caddyfile"], "old": []}
        with (
            self._index(image=">=1.15.0b1"),
            patch("composer.media_migration.inspect", return_value=exposed),
            patch.object(launcher, "_running_dlux_version", return_value=(1, 11, 0)),
            patch.object(launcher, "_baked_dlux_release", return_value="1.11.0"),
        ):
            result = launcher._check_media_privacy()
        self.assertNotIn("dlux update --version", result["fix"])
        self.assertIn("put the project image on 1.15.3 or later ('./start.sh pull'", result["fix"])
        self.assertEqual(guidance.next_command(result), "./start.sh pull")


# --- the Operations preview shows every repair a panel apply makes -----------------


class OperationsPreviewTests(_Project):
    """A panel apply runs `check --fix`, so its preview must list the stamp repair and the celery removal."""

    def repairs(self, services, celery_reason=""):
        from composer import ops

        launcher = SimpleNamespace(
            services=services,
            active_compose_files=["compose.yml"],
            _maintenance_compose_files=lambda: ["compose.yml"],
            _celery_unusable=lambda: celery_reason,
            _worker_fix_plan=lambda *_args: ("", ""),
        )
        quiet = {name: [] for name in ("_maintenance_repair", "_front_proxy_repair", "_relay_env_repair", "_worker_repair")}
        previous = os.getcwd()
        os.chdir(self.root)
        try:
            with patch.object(ops.deployment_check, "_PREVIEWABLE", ()), \
                    patch.multiple(ops.deployment_check, **{name: (lambda _launcher, value=value: value) for name, value in quiet.items()}):
                repairs, _digest = ops._dry_run_repairs(launcher, SimpleNamespace(file=None))
        finally:
            os.chdir(previous)
        return {repair["name"]: repair for repair in repairs}

    def test_a_half_restamped_stack_previews_the_stamp_repair(self):
        self.schema_5_project(header=5, env="3")

        repair = self.repairs(["web", "worker"])["stack-schema"]

        self.assertEqual(repair["files"], ["compose.yml"])
        self.assertIn('-  DLUX_STACK_SCHEMA: "3"', repair["diff"])
        self.assertIn('+  DLUX_STACK_SCHEMA: "5"', repair["diff"])

    def test_a_consistent_stack_previews_no_stamp_repair(self):
        self.schema_5_project(header=5)

        self.assertNotIn("stack-schema", self.repairs(["web", "worker"]))

    def test_celery_without_celery_in_its_image_previews_its_removal(self):
        self.schema_5_project(header=5)

        repair = self.repairs(["web", "worker", "celery"], "The project image has no Celery, so celery cannot start.")["celery"]

        self.assertIn("compose.yml", repair["files"])
        self.assertIn("-  celery:", repair["diff"])
        self.assertIn("no Celery", repair["note"])

    def test_a_usable_celery_previews_nothing(self):
        self.schema_5_project(header=5)

        self.assertNotIn("celery", self.repairs(["web", "worker", "celery"], ""))


if __name__ == "__main__":
    unittest.main()
