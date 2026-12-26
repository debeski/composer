"""A failed DjangoLux update tells its real reason, and every step is told while it runs.

The card said "executor operation failed" or "did not become healthy" whatever
had happened: the updater kept only the (always empty) error text of a streamed
Compose command, and in the two-container topology its result was written nowhere.
"""
import ast
import io
import json
import os
import time
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import patch

from composer import dlux_package_cli, executor_ops, failure_hints, package_report
from composer.dlux_package_update import PackageUpdateResult, apply_package_update, quarantine_message, rollback_package_update
from composer.dlux_runtime import DluxRuntime
from composer.launcher import DockerComposeLauncher
from composer.public_text import public_text
from composer.watcher import WatchRuntime
from tests.test_deploy_safety import _deploy
from tests.test_dlux_package_update import _FakeSource, _Ops

# What Docker Compose 5.8 printed for a pre_start step that Django's system check stopped.
CHECK_REFUSED = """\
 Container stack-worker-1 Recreated
 Container stack-worker-1 Starting
 Container stack-worker-1 service "worker" pre_start[1] exited with code 1: Applying
SystemCheckError: System check identified some issues:
ERRORS:
?: (dlux.W201) CONTENT_SECURITY_POLICY allows 'unsafe-inline', so injected script can run.
\tHINT: Set it to [SELF, NONCE].
WARNINGS:
?: (models.W042) other
System check identified 2 issues (0 silenced). (hook container bbd3d1f7c53c retained for inspection)
service "worker" pre_start[1] exited with code 1: Applying
SystemCheckError: System check identified some issues:
ERRORS:
?: (dlux.W201) CONTENT_SECURITY_POLICY allows 'unsafe-inline', so injected script can run.
\tHINT: Set it to [SELF, NONCE].
WARNINGS:
?: (models.W042) other
System check identified 2 issues (0 silenced). (hook container bbd3d1f7c53c retained for inspection)
"""
W201 = "worker did not start: dlux.W201: CONTENT_SECURITY_POLICY allows 'unsafe-inline', so injected script can run."
CRASHED = (
    'service "worker" pre_start[0] exited with code 1: Traceback (most recent call last):\n'
    '  File "/app/manage.py", line 22, in <module>\n    main()\n    ~~~~^^\n'
    'django.db.utils.ProgrammingError: relation "x" already exists (hook container f8 retained for inspection)\n'
)


class ReasonTests(unittest.TestCase):
    def test_a_refused_system_check(self):
        self.assertEqual(failure_hints.start_reason(CHECK_REFUSED), W201)

    def test_a_check_error_names_its_object(self):
        text = "SystemCheckError: System check identified some issues:\n\nERRORS:\nshop.Order.total: (fields.E130) No digits.\n"
        self.assertEqual(failure_hints.meaningful_line(text), "fields.E130: shop.Order.total: No digits.")

    def test_a_traceback(self):
        self.assertEqual(failure_hints.start_reason(CRASHED),
                         'worker did not start: django.db.utils.ProgrammingError: relation "x" already exists')

    def test_an_error_after_the_check_counts(self):
        text = "ERRORS:\n?: (a.E1) first\nValueError: later\n"
        self.assertEqual(failure_hints.error_line(text), "ValueError: later")

    def test_without_a_failed_step_compose_has_the_last_word(self):
        text = " Container x Starting\nError response from daemon: Bind for 0.0.0.0:80 failed: port is already allocated\n"
        self.assertIn("port is already allocated", failure_hints.start_reason(text))
        self.assertEqual(failure_hints.start_reason("Traceback\nValueError: a\nCommand timed out after 5 seconds"),
                         "Command timed out after 5 seconds")
        self.assertEqual(failure_hints.start_reason(""), "")

    def test_a_silent_step(self):
        self.assertEqual(failure_hints.start_reason('service "web" post_start[0] exited with code 7: '),
                         "web did not start: its post_start step ended with exit code 7")

    def test_a_step_without_an_error_names_how_it_ended(self):
        for code in (137, 247):  # 247: killed under DjangoLux's supervisor, which returns -9.
            self.assertEqual(
                failure_hints.start_reason(f'service "worker" pre_start[1] exited with code {code}:   Applying dlux.0042_index...'),
                f"worker did not start: its pre_start step was killed (exit code {code}), usually for running out of memory, "
                "after: Applying dlux.0042_index...")
        self.assertIn("exit 247", failure_hints.likely_cause("web", "", "247"))
        self.assertEqual(failure_hints.start_reason('service "worker" pre_start[0] exited with code 1: db is not ready'),
                         "worker did not start: its pre_start step ended with exit code 1, after: db is not ready")

    def test_a_warning_is_never_the_reason(self):
        text = ("SystemCheckError: System check identified some issues:\n\nERRORS:\n"
                "<class 'shop.admin.OrderAdmin'>: (admin.E108) The value of 'list_display[0]' refers to 'gone'.\n\n"
                "WARNINGS:\n?: (admin.W411) a context processor\n\nSystem check identified 2 issues (0 silenced).\n")
        self.assertEqual(failure_hints.error_line(text),
                         "admin.E108: <class 'shop.admin.OrderAdmin'>: The value of 'list_display[0]' refers to 'gone'.")
        self.assertEqual(failure_hints.error_line("ERRORS:\n?: The site has no key.\n\tHINT: Set one.\n"), "The site has no key.")
        self.assertEqual(failure_hints.error_line(
            "SystemCheckError: System check identified some issues:\nERRORS:\nWARNINGS:\n?: (a.W1) x"), "")

    def test_a_file_for_anyone_names_no_address_and_no_value(self):
        for line, public in (
            ('worker did not start: django.db.utils.OperationalError: connection to server at "172.20.0.2", port 5432 failed: '
             'password authentication failed for user "shop_admin"',
             "worker did not start: django.db.utils.OperationalError: connection to server at […], port 5432 failed: "
             "password authentication failed for user […]"),
            ("IntegrityError: duplicate key: Key (phone)=(0912345678) already exists.",
             "IntegrityError: duplicate key: Key (phone)=[…] already exists."),
            ('psycopg.errors.UniqueViolation: could not create unique index "a_key"\nDETAIL:  Key (email)=(someone@example.com) is duplicated.',
             "psycopg.errors.UniqueViolation: could not create unique index […]\nDETAIL: […]"),
            ("db-1  | DETAIL:  Failing row contains (1, Test Person).", "db-1  | DETAIL: […]"),
            ("LINE 1: SELECT 'Test Person'", "LINE 1: […]"),
            ('MIGRATE FAILED: invalid input syntax for type integer: "Test Person"',
             "MIGRATE FAILED: invalid input syntax for type integer: […]"),
            ('CommandError: insert or update violates foreign key constraint "shop_fk"',
             "CommandError: insert or update violates foreign key constraint […]"),
            ("QUERY:  SELECT 1 FROM shop", "QUERY: […]"),
            ('HINT:  Perhaps you meant "shop.owner".', "HINT: […]"),
            ("\tHINT: Set it to [SELF, NONCE].", "\tHINT: Set it to [SELF, NONCE]."),
            ('connection failed: FATAL:  password authentication failed for user "shop"',
             "connection failed: FATAL:  password authentication failed for user […]"),
            ("DataError: the value isn't valid: \"Test Person who…", "DataError: the value isn't valid: […]"),
            ("IntegrityError: Key (email)=(someone@exam…", "IntegrityError: Key (email)=[…]"),
            ("web: OSError: no route to 10.1.2.3:5432", "web: OSError: no route to [address]:5432"),
            (W201, W201),
        ):
            self.assertEqual(public_text(line), public)

    def test_a_value_with_line_breaks_is_left_out_whole(self):
        for said, public in (
            ("UniqueViolation: x\nDETAIL:  Key (note)=(first\nsecond) line\nthird) already exists.\nnext",
             "UniqueViolation: x\nDETAIL: […]\n[…]\n[…]\nnext"),
            ('DataError: invalid input: "first\nsecond"\nnext', "DataError: invalid input: […]\n[…]\nnext"),
            ('DataError: invalid input: "cut off…\nnext', "DataError: invalid input: […]\nnext"),
            ("DETAIL:  Key (a)=(b) is duplicated.\nnext", "DETAIL: […]\nnext"),
        ):
            self.assertEqual(public_text(said), public)
        lines = public_text('DataError: "open\n' + "x\n" * 80).splitlines()
        self.assertEqual((lines.count("[…]"), lines[-1]), (50, "x"), "one that never ends does not empty the log")

    def test_an_address_of_the_newer_kind_is_masked_and_a_time_is_not(self):
        for said, public in (
            ("connect to [fd00:ab::12]:5432 failed", "connect to [[address]]:5432 failed"),
            ("no route to fe80::1%eth0", "no route to [address]%eth0"), ("at ::1.", "at [address]."),
            ("2001:db8:0:1:2:3:4:5 refused", "[address] refused"), ("::ffff:10.0.0.7 refused", "::ffff:[address] refused"),
            ("at 12:34:56 on a:b:c", "at 12:34:56 on a:b:c"), ("std::string and x :: y", "std::string and x :: y"),
        ):
            self.assertEqual(public_text(said), public)

    def test_a_long_run_of_colons_does_not_hold_a_deploy_up(self):
        started = time.process_time()
        for said in (":" * 20000 + "x", "ab:" * 8000 + "xyz", ":" * 20000):
            self.assertEqual(public_text(said), said)
        self.assertLess(time.process_time() - started, 2)

    def test_the_card_gets_the_first_line(self):
        self.assertEqual(
            failure_hints.failure_reason("Services did not stay healthy:\n- web restarted once: it is crash-looping."),
            "Services did not stay healthy: web restarted once: it is crash-looping.")
        self.assertEqual(failure_hints.failure_reason("web unhealthy\n\ncelery logs:\nValueError: old"), "web unhealthy")
        self.assertEqual(failure_hints.failure_reason("\n"), "")
        self.assertEqual(len(failure_hints.failure_reason("x" * 900)), failure_hints.REASON_LIMIT)

    def test_a_failed_start_keeps_its_own_reason(self):
        detail = f"{W201}\n\nsummary\n\nworker logs:\nValueError: of an earlier run"
        self.assertEqual(failure_hints.failure_reason(detail), W201)


class LauncherTests(unittest.TestCase):
    def setUp(self):
        self.launcher = DockerComposeLauncher()
        self.launcher.get_compose_ps_entries = lambda include_all=False: (True, [], "")
        self.launcher.run_docker_compose = lambda args, timeout=None: (True, "", "")

    def test_the_reason_comes_first_even_when_the_summary_lost_it(self):
        noise = "".join(f"error line {n}\n" for n in range(80))
        detail = self.launcher.start_failure(CHECK_REFUSED + noise, "")
        self.assertEqual(detail.splitlines()[0], W201)
        self.assertNotIn("dlux.W201", "\n".join(detail.splitlines()[1:]))

    def test_a_failed_step_is_quoted_whole_and_once(self):
        detail = self.launcher.start_failure(CHECK_REFUSED, "")
        self.assertEqual(detail.split("\n\n")[1].splitlines(), [
            "worker, pre_start step, exit code 1:", "Applying", "SystemCheckError: System check identified some issues:", "ERRORS:",
            "?: (dlux.W201) CONTENT_SECURITY_POLICY allows 'unsafe-inline', so injected script can run.",
            "\tHINT: Set it to [SELF, NONCE].", "WARNINGS:", "?: (models.W042) other",
            "System check identified 2 issues (0 silenced).",
        ])

    def test_the_whole_step_is_read_from_the_container_compose_kept(self):
        """Compose quotes ten lines, and Django's warnings come after its errors."""
        quoted = ('service "worker" pre_start[1] exited with code 1: ?: (models.W042) a\n\tHINT: b\n'
                  "System check identified 4 issues (0 silenced). (hook container bbd3d1f7c53c retained for inspection)\n")
        log = ("SystemCheckError: System check identified some issues:\n\nERRORS:\n?: (dlux.W201) CONTENT_SECURITY_POLICY "
               "allows 'unsafe-inline', so injected script can run.\n\nWARNINGS:\n" + "?: (models.W042) a\n\tHINT: b\n" * 9)
        asked = []

        def run_command(argv, timeout=None, env=None):
            asked.append(argv)
            return True, "", log

        self.launcher.run_command = run_command
        detail = self.launcher.start_failure(quoted, "")
        self.assertEqual(asked, [["docker", "logs", "--tail", "300", "bbd3d1f7c53c"]])
        self.assertEqual(detail.splitlines()[0], W201)
        self.assertIn("ERRORS:", detail)
        self.launcher.run_command = lambda argv, timeout=None, env=None: (False, "", "no such container")
        self.assertIn("System check identified 4 issues", self.launcher.start_failure(quoted, "").splitlines()[0])

    def test_a_failed_health_check_names_its_own_services_reason(self):
        logs = {
            "web": "ImportError: cannot import name 'old_helper' from 'dlux.utils'\nWorker failed to boot.\n",
            "celery": "ModuleNotFoundError: No module named 'celery'\n", "quiet": "listening\n",
            "killed": "[INFO] Booting worker\n[ERROR] Worker (pid:7) was sent SIGKILL! Perhaps out of memory?\n[INFO] Booting worker\n",
            "arch": "exec /usr/local/bin/python: exec format error\n",
            "check": CHECK_REFUSED.split("Applying\n")[1],
        }
        asked = []

        def compose(args, timeout=None):
            asked.append(args)
            return True, logs[args[-1]], ""

        self.launcher.run_docker_compose = compose
        self.launcher.health_baseline = {"web": {"c1": (0, "2026-12-25T10:00:00Z")}}
        self.launcher.get_compose_ps_entries = lambda include_all=False: (True, [
            {"Service": "celery", "State": "exited", "ExitCode": 1}, {"Service": "web", "State": "running", "Health": "unhealthy"}], "")
        for service, reason in (
            ("web", "ImportError: cannot import name 'old_helper' from 'dlux.utils'"), ("killed", "it ran out of memory."),
            ("arch", "its image was built for another CPU architecture than this host."), ("quiet", "its log ends with: listening"),
            ("check", W201.split("start: ")[1]),
        ):
            self.assertEqual(self.launcher.service_failure([service]), f" {service}: {reason}")
        self.assertEqual(asked[0][-3:], ["--since", "2026-12-25T10:00:00Z", "web"])
        self.launcher.service_state = {"web": "failed"}
        detail = self.launcher.unstable_detail({"web": 1}, [])
        self.assertEqual(failure_hints.failure_reason(detail),
                         "Services did not stay healthy: web restarted once during the health check: it is crash-looping. "
                         "web: ImportError: cannot import name 'old_helper' from 'dlux.utils'")

    def test_an_old_crash_never_hides_the_failed_services_log(self):
        self.launcher.get_compose_ps_entries = lambda include_all=False: (True, [
            *({"Service": name, "State": "exited", "ExitCode": 1} for name in ("a", "b", "c")),
            {"Service": "web", "State": "running", "Health": "unhealthy"}], "")
        self.launcher.run_docker_compose = lambda args, timeout=None: (True, f"log of {args[-1]}", "")
        self.assertIn("log of web", self.launcher.collect_service_diagnostics(log_services=["web"]))
        self.assertIn("log of a", self.launcher.collect_service_diagnostics())

    def test_an_image_updates_public_files_are_masked_too(self):
        with TemporaryDirectory() as tmp:
            self.launcher.status_file, self.launcher.log_file = f"{tmp}/status.json", f"{tmp}/log.txt"
            self.launcher.write_status("failed", error='django.db.utils.DataError: invalid input: "Test Person 0912345678"\n' + "x\n" * 3000)
            for name in ("status.json", "log.txt"):
                text = Path(tmp, name).read_text()
                self.assertIn("DataError", text)
                self.assertNotIn("Test Person", text)
                self.assertLess(len(text), 7000)

    def test_a_warning_is_masked_in_the_status_file(self):
        with TemporaryDirectory() as tmp:
            self.launcher.status_file = f"{tmp}/status.json"
            self.launcher.deploy_warnings = ['Not recorded: psycopg.OperationalError: no user "shop" at 172.18.0.3']
            self.launcher.write_status("ready")
            self.assertEqual(json.loads(Path(tmp, "status.json").read_text())["warnings"],
                             ["Not recorded: psycopg.OperationalError: no user […] at [address]"])

    def test_an_image_from_a_registry_without_a_name_shows_no_address(self):
        with TemporaryDirectory() as tmp:
            self.launcher.status_file = f"{tmp}/status.json"
            self.launcher.gate_images = ["10.1.2.3:5000/shop:1", "debeski/shop:latest"]
            self.launcher.write_status("ready")
            self.assertEqual(json.loads(Path(tmp, "status.json").read_text())["target_images"],
                             ["[address]:5000/shop:1", "debeski/shop:latest"])

    def test_a_streamed_value_with_line_breaks_ends_with_its_phase(self):
        with TemporaryDirectory() as tmp:
            self.launcher.log_file = f"{tmp}/log.txt"
            with patch("sys.stdout"):
                for line in ("DETAIL:  Key (a)=(first", "Test Person", "third"):
                    self.launcher.emit_status("Post-start", line)
            self.launcher.write_status("failed")
            self.assertEqual(Path(tmp, "log.txt").read_text(), "[Post-start] DETAIL: […]\n[…]\n[…]\n— failed —\n")

    def test_a_streamed_line_is_masked_in_the_console_log(self):
        with TemporaryDirectory() as tmp:
            self.launcher.log_file = f"{tmp}/log.txt"
            refused = 'connection to server at "db" (172.18.0.3), port 5432 failed: FATAL:  no role for user "shop"'
            with patch("sys.stdout"):
                self.launcher.emit_status("Post-start", refused)
                self.launcher.emit_status("Post-start", "DETAIL:  Key (email)=(someone@example.com) is duplicated.")
                self.launcher.emit_status("Post-start", "\x1b[1m172.18.0.3 refused")
                self.launcher.emit_progress("Recreate", f"Container stack-web-1 Starting: {refused}")
            text = Path(tmp, "log.txt").read_text()
            self.assertEqual((text.count("connection to server"), text.count("DETAIL")), (2, 1))
            for value in ("172.18.0.3", "shop", "someone"):
                self.assertNotIn(value, text)

    def test_a_failed_start_and_restart_begin_with_the_reason(self):
        self.launcher.compose_config_json = lambda: {}
        self.assertNotEqual(_deploy(self.launcher, launch=(False, CHECK_REFUSED, "")), 0)
        self.assertEqual(self.launcher.statuses[-1][1].splitlines()[0], W201)
        launcher = DockerComposeLauncher()
        launcher.compose_config_json = lambda: {}
        launcher.get_compose_ps_entries = lambda include_all=False: (True, [], "")
        launcher.restart_containers = lambda: (False, CHECK_REFUSED, "")
        launcher.restart_mode = True
        self.assertNotEqual(_deploy(launcher), 0)
        self.assertEqual((launcher.launched, launcher.statuses[-1][1].splitlines()[0]), ([], W201))

    def test_a_failed_post_start_task_begins_with_the_reason(self):
        self.launcher.parse_post_start_commands = lambda: ([("web", "seed")], False)
        self.launcher.service_state = {"web": "healthy"}
        self.launcher.run_docker_compose_streaming = lambda args, progress_callback=None: (
            False, "Traceback (most recent call last):\nValueError: the seed file is missing\n", "")
        with patch("sys.stdout"):
            _ok, detail = self.launcher.run_post_start_hooks()
        self.assertEqual(failure_hints.failure_reason(detail), "web: post_start command failed: ValueError: the seed file is missing")

    def test_a_health_timeout_names_the_reason(self):
        self.launcher.services, self.launcher.service_state = ["web"], {"web": "failed"}
        self.launcher.get_compose_ps_entries = lambda include_all=False: (True, [{"Service": "web", "State": "exited", "ExitCode": 137}], "")
        with patch("composer.health_monitor.HEALTH_TIMEOUT", 0):
            ok, detail = self.launcher.monitor_health()
        self.assertFalse(ok)
        self.assertRegex(detail.splitlines()[0], r"^Containers failed to become healthy: web \(failed\)\. web: .*exit 137")

    def test_any_other_failure_keeps_the_summary(self):
        detail = self.launcher.start_failure("Container x Starting\nError response from daemon: port is already allocated", "")
        self.assertEqual(detail.splitlines()[0], "Error response from daemon: port is already allocated")

    def test_the_updater_passes_the_whole_failure_on(self):
        args = SimpleNamespace(file=None, dev=False)
        for failing in ("recreate", "restart"):
            with self.subTest(failing), patch.multiple(
                DockerComposeLauncher,
                resolve_active_compose_files=lambda self: None,
                compose_config_json=lambda self: {"services": {"web": {}, "worker": {}}},
                resolve_secrets=lambda self: (True, ""),
                migration_applier_services=lambda self: ["worker"],
                recreate_containers=lambda self, services: (failing != "recreate", CHECK_REFUSED, ""),
                restart_containers=lambda self: (failing != "restart", CHECK_REFUSED, ""),
                collect_service_diagnostics=lambda self, **kwargs: "worker logs:\nmore",
            ):
                restart, _health = dlux_package_cli._build_operations(args, ["web", "worker"])
                ok, detail = restart()
            self.assertFalse(ok)
            self.assertEqual(detail.splitlines()[0], W201)
            self.assertIn("worker logs:\nmore", detail)


class NobodyDropsTheOutputTests(unittest.TestCase):
    """A streamed command returns everything as its output and an empty error."""

    STREAMED = {"recreate_containers", "restart_containers", "launch_containers", "pull_images",
                "run_docker_compose_streaming", "run_command_streaming"}

    def test_every_caller_keeps_it(self):
        dropped = []
        for path in sorted((Path(__file__).resolve().parent.parent / "composer").rglob("*.py")):
            tree = ast.parse(path.read_text(encoding="utf-8"))
            for scope in [node for node in ast.walk(tree) if isinstance(node, ast.FunctionDef)]:
                used = {node.id for node in ast.walk(scope) if isinstance(node, ast.Name) and isinstance(node.ctx, ast.Load)}
                for node in ast.walk(scope):
                    if not (isinstance(node, ast.Assign) and isinstance(node.value, ast.Call)
                            and isinstance(node.value.func, ast.Attribute) and node.value.func.attr in self.STREAMED
                            and isinstance(node.targets[0], ast.Tuple) and len(node.targets[0].elts) == 3):
                        continue
                    name = getattr(node.targets[0].elts[1], "id", "_")
                    if name not in used:
                        dropped.append(f"{path.name}:{node.lineno} {node.value.func.attr}")
        self.assertEqual(dropped, [])


class _Volume(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.runtime = DluxRuntime(self.root / "runtime")
        self.state = self.runtime.state_dir
        self.state.mkdir(parents=True)
        self.status = self.state / "deploy-status.json"
        self.result = self.state / package_report.RESULT_FILENAME
        self.environment = patch.dict(os.environ)
        self.environment.start()
        self.addCleanup(self.environment.stop)
        for name in ("COMPOSER_REQUEST_TOKEN", "COMPOSER_OPERATION_ID"):
            os.environ.pop(name, None)

    def ask(self, token="run-1", answered=""):
        (self.state / package_report.REQUEST_FILENAME).write_text(json.dumps({"token": token}))
        if answered:
            (self.state / f"{package_report.REQUEST_FILENAME}.ack").write_text(json.dumps({"token": answered}))

    def read(self, path):
        return json.loads(path.read_text(encoding="utf-8"))

    def update(self, ops, report, **kwargs):
        seen = []

        def on_step(name, message):
            report.step(name, message)
            seen.append(self.read(self.status) if self.status.exists() else {})

        result = apply_package_update(
            self.runtime, restart=ops.restart, health_check=ops.health, source=_FakeSource(self.root),
            workdir=self.root, on_step=on_step, **kwargs)
        report.finish(result)
        return result, seen


class UpdateTests(_Volume):
    def test_the_reason_reaches_the_message_the_record_and_the_result(self):
        self.ask()
        detail = f"{W201}\n\nservice state\n\nworker logs:\nTraceback line"
        report = package_report.PackageReport(str(self.status), operation_id="op-1")
        result, _seen = self.update(_Ops(restarts=[(False, detail), (True, "")]), report)
        self.assertEqual(result.message, f"{W201} Rolled back to the image release.")
        self.assertEqual(self.runtime.quarantined_reason("1.8.0"), W201.rstrip("."))
        public, private = self.read(self.status), self.read(self.result)
        for document in (public, private):
            self.assertEqual((document["status"], document["request_token"], document["operation_id"], document["kind"]),
                             ("rolled_back", "run-1", "op-1", "package"))
            self.assertEqual(document["error"], result.message)
        self.assertTrue(private["rolled_back"])
        self.assertNotIn("rolled_back", public, "DjangoLux before 1.20.0b2 shows that as a completed update")
        self.assertNotIn("Traceback line", json.dumps(public))
        self.assertIn("Traceback line", private["detail"])

    def test_a_rollback_that_fails_too_tells_both(self):
        report = package_report.PackageReport(str(self.status))
        result, _seen = self.update(
            _Ops(restarts=[(True, ""), (False, "db did not start: no space left on device")],
                 healths=[(False, "Containers failed to become healthy: web (unhealthy)")]), report)
        self.assertTrue(result.critical)
        self.assertIn("web (unhealthy). The previous release was restored", result.message)
        self.assertIn("either: db did not start: no space left on device.", result.message)
        self.assertEqual(self.read(self.status)["status"], "failed")

    def test_every_step_is_told_while_it_runs(self):
        self.ask()
        report = package_report.PackageReport(str(self.status))
        result, seen = self.update(_Ops(), report)
        self.assertTrue(result.ok, result.message)
        self.assertEqual([document["status"] for document in seen if document.get("step")][:5],
                         ["checking", "staging", "switching", "restarting", "verifying_health"])
        last = self.read(self.status)
        self.assertEqual((last["status"], last["request_token"]), ("completed", "run-1"))
        self.assertNotIn("error", last)
        self.assertIn("Staging DjangoLux 1.8.0", last["log"])
        self.assertNotIn("done", last["log"])

    def test_a_wait_for_pypi_is_told_while_it_lasts(self):
        """`dlux update` against a PyPI that does not answer: 40 seconds without a word before."""
        from composer import dlux_release_source as source

        self.ask()
        told = []

        def slept(seconds):
            told.append((seconds, self.read(self.status), stdout.getvalue().splitlines()[-1]))

        def obtain(*args, **kwargs):
            return real(*args, opener=unanswered, sleep=slept, **kwargs)

        def unanswered(*_args, **_kwargs):
            raise TimeoutError("timed out")

        real, stdout = source.obtain, io.StringIO()
        for argv, status in ((["--status-file", str(self.status)], "checking"), (["--dry-run"], None)):
            args = dlux_package_cli.parse_dlux_update_args(["--runtime-root", str(self.runtime.root), *argv])
            told.clear()
            with patch.object(source, "obtain", obtain), redirect_stdout(stdout), patch("sys.stderr"):
                self.assertEqual(dlux_package_cli.run_dlux_update(args, []), 1)
            self.assertEqual([seconds for seconds, *_rest in told], list(source.RETRY_DELAYS))
            for seconds, document, printed in told:
                line = f"Could not read the DjangoLux release index (TimeoutError: timed out). Trying again in {seconds} seconds"
                self.assertEqual(printed, f"⟳ {line}")
                if status:
                    self.assertEqual((document["status"], document["log"][-1]), (status, line))

    def test_going_back_is_a_step_of_its_own(self):
        report = package_report.PackageReport(str(self.status))
        _result, seen = self.update(_Ops(healths=[(False, "web unhealthy"), (True, "")]), report)
        self.assertEqual([document["status"] for document in seen][-3:-1], ["rolling_back", "rolling_back"])

    def test_a_rollback_reports_too(self):
        for version in ("1.7.0", "1.8.0"):
            (self.runtime.release_path(version) / "dlux").mkdir(parents=True)
            (self.runtime.release_path(version) / "dlux" / "release-manifest.json").write_text(
                json.dumps({"schema_version": 1, "version": version, "inline_safe": True}))
        self.runtime.activate("1.8.0")
        told = []
        result = rollback_package_update(
            self.runtime, restart=lambda: (False, W201), health_check=lambda: (True, ""),
            on_step=lambda name, message: told.append(name))
        self.assertEqual(told, ["activating", "restarting"])
        self.assertEqual(result.message, f"Rollback did not become healthy: {W201}")
        self.assertEqual(result.detail, W201)

    def test_dlux_rollback_reports_while_it_works(self):
        for version in ("1.7.0", "1.8.0"):
            (self.runtime.release_path(version) / "dlux").mkdir(parents=True)
            (self.runtime.release_path(version) / "dlux" / "release-manifest.json").write_text(
                json.dumps({"schema_version": 1, "version": version, "inline_safe": True}))
        self.runtime.activate("1.8.0")
        args = dlux_package_cli.parse_dlux_update_args(
            ["--runtime-root", str(self.runtime.root), "--backup", "skip", "--status-file", str(self.status)], action="rollback")
        seen = []
        restart = lambda: seen.append(self.read(self.status)) or (True, "")
        command = dlux_package_cli.update_command
        with patch.object(command, "_build_operations", return_value=(restart, lambda: (True, ""))), \
                patch.object(command, "_restart_problem", return_value=None), \
                patch.object(command.image_version, "_baked_version_probe", return_value=lambda: "1.6.0"), patch("sys.stdout"):
            self.assertEqual(dlux_package_cli.run_dlux_update(args, []), 0)
        self.assertEqual((seen[0]["status"], seen[0]["mode"]), ("restarting", "rollback"))
        self.assertIn("Activating DjangoLux 1.7.0", seen[0]["log"])

    def test_a_report_that_cannot_be_written_stops_nothing(self):
        (self.root / "a-file").touch()
        result, _seen = self.update(_Ops(), package_report.PackageReport(str(self.root / "a-file" / "status.json")))
        self.assertTrue(result.ok, result.message)

    def test_an_unusable_pointer_stays_when_the_restart_cannot_work(self):
        self.runtime.active_file.write_text("not json")
        restarts = []
        result = rollback_package_update(
            self.runtime, restart=lambda: restarts.append(1) or (True, ""), health_check=lambda: (True, ""),
            restart_problem=lambda: "worker cannot be recreated.")
        self.assertEqual((result.ok, result.critical, restarts), (False, False, []))
        self.assertIn("Nothing was changed: worker cannot be recreated.", result.message)
        self.assertEqual(self.runtime.active_file.read_text(), "not json")

    def test_nothing_is_written_without_a_status_file(self):
        self.update(_Ops(), package_report.PackageReport(None))
        self.assertFalse(self.status.exists() or self.result.exists())

    def test_a_full_disk_while_going_back_keeps_both_reasons(self):
        full = OSError(28, "No space left on device")
        with patch.object(DluxRuntime, "quarantine", side_effect=full):
            result, _seen = self.update(
                _Ops(restarts=[(False, W201), (True, "")]), package_report.PackageReport(str(self.status)))
        self.assertEqual((result.critical, result.rolled_back), (False, True), "the site comes back first")
        with patch.object(DluxRuntime, "restore", side_effect=full):
            result, _seen = self.update(_Ops(restarts=[(False, W201)]), package_report.PackageReport(str(self.status)))
        self.assertTrue(result.critical)
        self.assertIn(W201, result.message)
        self.assertIn("Rollback also failed: [Errno 28] No space left on device", result.message)

    def test_an_unexpected_error_is_told_too(self):
        args = dlux_package_cli.parse_dlux_update_args(
            ["--runtime-root", str(self.runtime.root), "--backup", "skip", "--status-file", str(self.status)])

        def apply(*_args, on_step, **_kwargs):
            on_step("activating", "Activating DjangoLux 1.8.0")
            raise RuntimeError("something odd")

        with patch.object(dlux_package_cli.update_command, "_build_operations", return_value=(None, None)), \
                patch.object(dlux_package_cli.update_command, "apply_package_update", apply), patch("sys.stderr"), patch("sys.stdout"):
            self.assertEqual(dlux_package_cli.run_dlux_update(args, []), 3)
        self.assertEqual(self.read(self.status)["error"],
                         "Composer stopped at the step “Activating DjangoLux 1.8.0”: RuntimeError: something odd")
        self.assertIn("Traceback", self.read(self.result)["detail"])

    def test_one_update_has_one_log(self):
        """The agent downloads, the executor goes on."""
        package_report.PackageReport(str(self.status), token="run-1").step("downloading", "Downloading it")
        following = package_report.PackageReport(str(self.status), token="run-1")
        following.step("staging", "Staging it")
        self.assertEqual(self.read(self.status)["log"], ["Downloading it", "Staging it"])
        self.assertEqual(package_report.PackageReport(str(self.status), token="run-2").lines, [])

    def test_a_result_with_much_arabic_is_read(self):
        report = package_report.PackageReport(str(self.status), operation_id="op-1")
        report.finish(PackageUpdateResult(ok=False, message=W201, detail="خطأ في الخدمة " * 2000))
        self.assertGreater(self.result.stat().st_size, 65536)
        self.assertEqual(package_report.read_result(self.state, operation_id="op-1")["message"], W201)

    def test_the_public_file_masks_what_the_database_said(self):
        said = 'worker did not start: django.db.utils.OperationalError: server at "172.20.0.2" refused user "shop"'
        package_report.PackageReport(str(self.status)).finish(PackageUpdateResult(ok=False, message=said))
        self.assertNotIn("172.20.0.2", self.status.read_text())
        self.assertNotIn("shop", self.status.read_text())
        self.assertEqual(self.read(self.result)["message"], said)

    def test_the_databases_own_line_is_masked_in_a_report(self):
        report = package_report.PackageReport(str(self.status))
        for said in ('db did not start: FATAL:  no role for user "shop"', 'web: ERROR:  duplicate key "shop"\nDETAIL:  Key (a)=(shop).'):
            report.note(said)
            report.finish(PackageUpdateResult(ok=False, message=said))
            self.assertIn(said[:20], self.read(self.status)["error"])
            self.assertNotIn("shop", self.status.read_text())

    def test_the_reason_of_a_quarantine_is_masked_in_a_report(self):
        (self.runtime.release_path("1.8.0") / "dlux").mkdir(parents=True)
        self.runtime.quarantine("1.8.0", reason='db did not start: FATAL:  no role for user "shop"')
        said = quarantine_message(self.runtime, "1.8.0", refused=True)
        package_report.PackageReport(str(self.status)).finish(PackageUpdateResult(ok=False, message=said))
        self.assertIn("is quarantined", self.status.read_text())
        self.assertNotIn("shop", self.status.read_text())

    def test_an_answered_request_is_not_this_update(self):
        self.ask("run-1", answered="run-1")
        self.assertEqual(package_report.pending_request_token(self.state), "")
        os.environ["COMPOSER_REQUEST_TOKEN"] = "run-2"
        self.assertEqual(package_report.PackageReport(str(self.status)).common["request_token"], "run-2")

    def test_secrets_stay_out_of_both_files(self):
        report = package_report.PackageReport(str(self.status))
        report.finish(PackageUpdateResult(ok=False, message="password=hunter2", detail="API_TOKEN=abc123secret"))
        self.assertNotIn("hunter2", self.status.read_text())
        self.assertNotIn("abc123secret", self.result.read_text())

    def test_a_quarantined_release_keeps_the_databases_line_apart(self):
        (self.runtime.release_path("1.8.0") / "dlux").mkdir(parents=True)
        self.runtime.quarantine("1.8.0", reason='db did not start: FATAL:  no role for user "shop"')
        result, _seen = self.update(_Ops(), package_report.PackageReport(str(self.status)), target_version="1.8.0")
        self.assertIn("is quarantined", result.message)
        self.assertNotIn('"shop"', self.status.read_text().replace('\\"', '"'))


class TwoContainersTests(_Volume):
    """The agent stages and answers, the executor swaps and restarts."""

    def swap(self, code, outcome=None, said=""):
        def run(argv, env):
            self.argv = argv
            if outcome:
                self.result.write_text(json.dumps({"operation_id": env["COMPOSER_OPERATION_ID"], **outcome}))
            return code, said

        with patch.dict(os.environ, {"COMPOSER_STATUS_FILE": str(self.status)}), patch.object(executor_ops.child_process, "_run", run):
            return executor_ops.updates._run_dlux_package_apply(
                "op-1", {"version": "1.8.0", "filename": "a.whl", "sha256": "0" * 64})

    def test_the_executor_writes_the_status_and_answers_with_the_reason(self):
        self.assertEqual(self.swap(1, {"message": W201}), (1, W201))
        self.assertEqual(self.argv[-2:], ["--status-file", str(self.status)])

    def test_a_rollback_reports_to_the_same_file(self):
        with patch.dict(os.environ, {"COMPOSER_STATUS_FILE": str(self.status)}), \
                patch.object(executor_ops.child_process, "_run", return_value=(0, "")) as run:
            executor_ops.updates._run_dlux_package_rollback("op-1")
        self.assertEqual(run.call_args.args[0][-3:], ["rollback", "--status-file", str(self.status)])

    def test_a_service_that_does_not_come_back_says_why(self):
        env = {"COMPOSER_AGENT_RESTART_SERVICES": "mailer"}
        row = {"name": "mailer", "can_start": True, "can_stop": True}
        control = executor_ops.service_control
        for act in (lambda: control._run_recreate("op-1", "mailer"),
                    lambda: control._run_service_lifecycle("op-1", "mailer", "start")):
            with patch.dict(os.environ, env), patch("composer.ops._service_table", return_value=[row]), patch.multiple(
                    DockerComposeLauncher, resolve_active_compose_files=lambda self: None, resolve_secrets=lambda self: (True, ""),
                    compose_config_json=lambda self: {"services": {"worker": {}}},
                    run_docker_compose=lambda self, *a, **k: (False, "", CHECK_REFUSED),
                    collect_service_diagnostics=lambda self, **kwargs: ""):
                self.assertEqual(act(), (1, W201))

    def test_an_error_the_agent_met_is_masked_for_anyone(self):
        log = self.state / "deploy-log.txt"
        for status_file in (str(self.status), None):
            watch = WatchRuntime(SimpleNamespace(
                trigger_file=str(self.state / "update-request.json"), status_file=status_file, log_file=str(log), interval=2,
                dev=False, file=None, check_image=[], availability_file=None, check_interval=3600))
            watch.maybe_check_package_availability = lambda force=False: None
            with patch("sys.stdout"):
                watch.process_package({"token": f"run-{status_file}"}, runner=lambda *a: (1, 'django.db.utils.DataError: bad "Test Person" at 10.1.2.3'))
        for path in (self.status, log):
            self.assertIn("DataError", path.read_text())
            self.assertNotIn("Test Person", path.read_text())
            self.assertNotIn("10.1.2.3", path.read_text())

    def test_the_answer_is_never_another_updates(self):
        self.assertEqual(self.swap(1, {"message": W201, "operation_id": "op-0"}, said="how it ended"), (1, "how it ended"))
        self.assertEqual(self.swap(1, said="Another Composer operation is running"),
                         (1, "Another Composer operation is running"))
        self.assertEqual(self.swap(0, {"message": "active"}), (0, ""))

    def test_the_card_gets_the_reason(self):
        self.ask()
        watch = WatchRuntime(SimpleNamespace(
            trigger_file=str(self.state / "update-request.json"), status_file=str(self.status), log_file=None, interval=2,
            dev=False, file=None, check_image=[], availability_file=None, check_interval=3600))
        watch.maybe_check_package_availability = lambda force=False: None

        def runner(mode, version, token, operation_id):
            package_report.PackageReport(str(self.status), token=token, operation_id="op-1").finish(PackageUpdateResult(
                ok=False, rolled_back=True, version="1.8.0", message=f"{W201} Rolled back to 1.7.0."))
            return 1, f"{W201} Rolled back to 1.7.0."

        self.assertEqual(watch.process_package({"token": "run-1"}, runner=runner), 1)
        document = self.read(self.status)
        self.assertEqual((document["status"], document["request_token"]), ("failed", "run-1"))
        self.assertEqual(document["error"], f"{W201} Rolled back to 1.7.0.")
        self.assertEqual(document["message"], document["error"])

    def test_one_container_keeps_its_childs_reason(self):
        """There the child's answer is only its exit code."""
        self.ask()
        log = self.state / "deploy-log.txt"
        watch = WatchRuntime(SimpleNamespace(
            trigger_file=str(self.state / "update-request.json"), status_file=str(self.status), log_file=str(log), interval=2,
            dev=False, file=None, check_image=[], availability_file=None, check_interval=3600))
        watch.maybe_check_package_availability = lambda force=False: None
        said = f"{W201} Rolled back to 1.7.0."

        def runner(mode, version, token, operation_id):
            package_report.PackageReport(str(self.status), token=token).finish(
                PackageUpdateResult(ok=False, rolled_back=True, message=said))
            return 1, ""

        watch.process_package({"token": "run-1"}, runner=runner)
        self.assertEqual(self.read(self.status)["error"], said)
        self.assertIn(said, log.read_text())

    def test_every_failed_operation_says_why(self):
        import sys

        def run(script, record=None):
            if record:
                self.status.write_text(json.dumps(record))
            env = {**os.environ, "COMPOSER_OPERATION_ID": "op-1", "COMPOSER_STATUS_FILE": str(self.status)}
            with patch("sys.stdout"):
                return executor_ops._run([sys.executable, "-c", script], env)

        self.assertEqual(run("print('✖ Cannot do it.'); raise SystemExit(1)"), (1, "Cannot do it."))
        self.assertEqual(run("print('✖ ERROR:'); print('  port is taken'); raise SystemExit(2)"), (2, "port is taken"))
        self.assertEqual(run(f"print('✖ ERROR:'); print('  Failed to restart containers'); print(); print({W201!r}); raise SystemExit(1)"),
                         (1, W201))
        self.assertEqual(run("print('docker: Error response from daemon: no space left.'); raise SystemExit(125)"),
                         (125, "docker: Error response from daemon: no space left."))
        self.assertEqual(run("raise ValueError('odd')"), (1, "ValueError: odd"))
        self.assertEqual(run("raise SystemExit(4)"), (4, "The Composer process ended with exit code 4."))
        self.assertEqual(run("import os; os.kill(os.getpid(), 9)"), (-9, "The Composer process was ended by signal 9."))
        record = {"operation_id": "op-1", "status": "failed", "error": f"{W201}\n\nmore"}
        self.assertEqual(run("raise SystemExit(1)", record), (1, W201))
        self.assertEqual(run("raise SystemExit(1)", {**record, "operation_id": "op-0"})[1], "The Composer process ended with exit code 1.")
        self.assertEqual(run("pass"), (0, ""))

    def test_the_download_is_a_step_too(self):
        from composer.agent import ComposerAgent

        agent = SimpleNamespace(args=SimpleNamespace(status_file=str(self.status)),
                                watch=SimpleNamespace(runtime_root=str(self.runtime.root)))
        told = []

        def stage(_root, _version, *, say):
            told.append(self.read(self.status))
            say("PyPI does not answer. Trying again in 10 seconds")
            told.append(self.read(self.status))
            return {"version": "1.8.0"}

        with patch("composer.dlux_package_stage.stage_release", side_effect=stage), patch("sys.stdout"), \
                patch("composer.executor_client.run_operation", return_value=(0, "")):
            self.assertEqual(ComposerAgent._staged_package_update(agent, "apply", "1.8.0", "run-1", ""), (0, ""))
        for document in told:
            self.assertEqual((document["status"], document["request_token"]), ("downloading", "run-1"))
        self.assertEqual([document["log"][1:] for document in told], [[], ["PyPI does not answer. Trying again in 10 seconds"]])


if __name__ == "__main__":
    unittest.main()
