"""A failed DjangoLux update tells its real reason, and every step is told while it runs.

The card said "executor operation failed" or "did not become healthy" whatever
had happened: the updater kept only the (always empty) error text of a streamed
Compose command, and in the two-container topology its result was written nowhere.
"""
import ast
import json
import os
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import patch

from composer import dlux_package_cli, executor_ops, failure_hints, package_report
from composer.dlux_package_update import PackageUpdateResult, apply_package_update, rollback_package_update
from composer.dlux_runtime import DluxRuntime
from composer.launcher import DockerComposeLauncher
from composer.watcher import WatchRuntime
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

    def test_a_failed_health_check_adds_what_the_log_ends_with(self):
        detail = ("Containers failed to become healthy: web (unhealthy)\n\nService state:\n- web: state=running\n\n"
                  "web logs:\nstarting\nImproperlyConfigured: no key\n\nNext steps:\n- read more")
        self.assertEqual(failure_hints.failure_reason(detail),
                         "Containers failed to become healthy: web (unhealthy). web: ImproperlyConfigured: no key")
        self.assertEqual(
            failure_hints.failure_reason("Services did not stay healthy:\n- web restarted once: it is crash-looping."),
            "Services did not stay healthy: web restarted once: it is crash-looping.")
        self.assertEqual(failure_hints.failure_reason("web unhealthy"), "web unhealthy")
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
        noise = "".join(f"error line {n}\n" for n in range(40))
        detail = self.launcher.start_failure(CHECK_REFUSED + noise, "")
        self.assertEqual(detail.splitlines()[0], W201)
        self.assertNotIn("dlux.W201", "\n".join(detail.splitlines()[1:]))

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
            self.assertEqual((document["error"], document["rolled_back"]), (result.message, True))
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

    def test_nothing_is_written_without_a_status_file(self):
        self.update(_Ops(), package_report.PackageReport(None))
        self.assertFalse(self.status.exists() or self.result.exists())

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


class TwoContainersTests(_Volume):
    """The agent stages and answers, the executor swaps and restarts."""

    def swap(self, code, outcome=None, said=""):
        def run(argv, env):
            self.argv = argv
            if outcome:
                self.result.write_text(json.dumps({"operation_id": env["COMPOSER_OPERATION_ID"], **outcome}))
            return code, said

        with patch.dict(os.environ, {"COMPOSER_STATUS_FILE": str(self.status)}), patch.object(executor_ops, "_run", run):
            return executor_ops._run_dlux_package_apply(
                "op-1", {"version": "1.8.0", "filename": "a.whl", "sha256": "0" * 64})

    def test_the_executor_writes_the_status_and_answers_with_the_reason(self):
        self.assertEqual(self.swap(1, {"message": W201}), (1, W201))
        self.assertEqual(self.argv[-2:], ["--status-file", str(self.status)])

    def test_the_answer_is_never_another_updates(self):
        self.assertEqual(self.swap(1, {"message": W201, "operation_id": "op-0"}), (1, ""))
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
        self.assertEqual((document["status"], document["request_token"], document["rolled_back"]), ("failed", "run-1", True))
        self.assertEqual(document["error"], f"{W201} Rolled back to 1.7.0.")
        self.assertEqual(document["message"], document["error"])

    def test_the_download_is_a_step_too(self):
        from composer.agent import ComposerAgent

        agent = SimpleNamespace(args=SimpleNamespace(status_file=str(self.status)),
                                watch=SimpleNamespace(runtime_root=str(self.runtime.root)))
        told = []
        with patch("composer.dlux_package_stage.stage_release",
                   side_effect=lambda *a: told.append(self.read(self.status)) or {"version": "1.8.0"}), \
                patch("composer.executor_client.run_operation", return_value=(0, "")):
            self.assertEqual(ComposerAgent._staged_package_update(agent, "apply", "1.8.0", "run-1", ""), (0, ""))
        self.assertEqual((told[0]["status"], told[0]["request_token"]), ("downloading", "run-1"))


if __name__ == "__main__":
    unittest.main()
