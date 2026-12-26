"""Answering DjangoLux's Operations requests.

The request names an operation and nothing else: no command, no path, no flags.
These tests hold that boundary, the token matching that keeps a stale answer
from being read as the current one, and the rule that one request is answered
exactly once — including across a restart of this process.
"""

import errno
import json
import uuid
import os
import subprocess
import sys
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import patch

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from composer.ops import MAX_FINDINGS, OpsResponder, _trim, compose_digest
from composer.watcher import WatchRuntime


def _args(trigger, **overrides):
    base = dict(
        trigger_file=str(trigger), package_trigger_file=None, status_file=None,
        log_file=None, interval=2, dev=False, file=None, check_image=[],
        availability_file=None, check_interval=900,
    )
    base.update(overrides)
    return SimpleNamespace(**base)


class OpsResponderTests(unittest.TestCase):
    def setUp(self):
        self._tmp = TemporaryDirectory()
        self.state = Path(self._tmp.name)
        self.addCleanup(self._tmp.cleanup)
        self.runtime = WatchRuntime(_args(self.state / "image-update-request.json"))
        self.responder = OpsResponder(self.runtime)

    def _request(self, operation="check", token="run-1"):
        (self.state / "ops-request.json").write_text(
            json.dumps({"schema_version": 1, "token": token, "operation": operation}),
            encoding="utf-8",
        )

    def _result(self):
        return json.loads((self.state / "ops-result.json").read_text(encoding="utf-8"))

    def _ack(self):
        return json.loads((self.state / "ops-request.json.ack").read_text(encoding="utf-8"))

    def _findings(self, findings, exit_code=0):
        return patch.dict(
            "composer.ops.responder.HANDLERS",
            {"check": lambda runtime, request: {
                "exit_code": exit_code, "composer_version": "1.5.0", "findings": findings,
            }},
        )

    def test_a_request_is_answered_with_a_token_matched_result(self):
        self._request()
        with self._findings([{"level": "ok", "name": "docker", "message": "reachable"}]):
            self.assertEqual(self.responder.answer(), "run-1")
        self.assertEqual(self._result()["token"], "run-1")
        self.assertEqual(self._result()["findings"][0]["name"], "docker")
        self.assertEqual(self._ack()["token"], "run-1")
        self.assertEqual(self._ack()["error"], "")

    def test_what_the_panel_shows_as_text_carries_no_terminal_controls(self):
        # O3: composer output read back for the Operations panel kept its ESC[2K and colours.
        self._request()
        with patch.dict("composer.ops.responder.HANDLERS", {"check": lambda runtime, request: {
            "exit_code": 0, "findings": [{"level": "warn", "name": "x", "message": "\x1b[33mwarned\x1b[0m"}],
            "repairs": [{"name": "r", "files": [], "diff": "", "note": "\x1b[2Knote"}],
            "logs": "\x1b[2Kline\r\n",
        }}):
            self.responder.answer()
        result = self._result()
        self.assertEqual(result["findings"][0]["message"], "warned")
        self.assertEqual(result["repairs"][0]["note"], "note")
        self.assertEqual(result["logs"], "line\n")
        self._request(token="run-2")
        with patch.dict("composer.ops.responder.HANDLERS", {"check": lambda runtime, request: (_ for _ in ()).throw(
                ValueError("\x1b[31mrefused\x1b[0m"))}):
            self.responder.answer()
        self.assertEqual(self._result()["error"], "refused")
        self.assertEqual(self._ack()["error"], "refused")

    def test_a_check_that_finds_problems_still_answers(self):
        self._request()
        with self._findings([{"level": "fail", "name": "topology", "message": "none"}], exit_code=1):
            self.responder.answer()
        self.assertEqual(self._ack()["exit_code"], 1)
        self.assertEqual(self._ack()["error"], "", "a finding is not an operation failure")

    def test_the_same_request_is_not_answered_twice(self):
        self._request()
        calls = []
        with patch.dict("composer.ops.responder.HANDLERS", {"check": lambda runtime, request: (calls.append(1), {"findings": []})[1]}):
            self.responder.answer()
            self.responder.answer()
        self.assertEqual(len(calls), 1)

    def test_an_answered_request_is_not_repeated_after_a_restart(self):
        self._request()
        with self._findings([]):
            self.responder.answer()
        restarted = OpsResponder(WatchRuntime(_args(self.state / "image-update-request.json")))
        self.assertIsNone(restarted.pending())

    def test_an_answer_that_cannot_be_written_is_kept_and_the_operation_not_repeated(self):
        self._request(operation="service-restart")
        calls = []
        full = OSError(errno.ENOSPC, "No space left on device")
        with patch.dict("composer.ops.responder.HANDLERS", {
            "service-restart": lambda runtime, request: (calls.append(1), {"exit_code": 0, "findings": []})[1],
        }), patch("builtins.print"):
            with patch("composer.safe_files.shared_volume.os.fsync", side_effect=full):
                for _ in range(3):
                    self.assertIsNone(self.responder.answer())
            self.assertEqual(len(calls), 1)
            self.assertFalse(self.responder.ack.exists())
            self.assertIsNotNone(self.responder.pending(), "the answer is still owed")
            self.assertEqual(self.responder.answer(), "run-1")
        self.assertEqual(len(calls), 1)
        self.assertEqual(self._result()["token"], "run-1")
        self.assertEqual(self._ack()["recent_tokens"], ["run-1"])
        self.assertIsNone(self.responder.pending())

    def _answer_with(self, **result):
        self._request()
        with patch.dict("composer.ops.responder.HANDLERS", {"check": lambda runtime, request: {"exit_code": 0, **result}}):
            self.assertEqual(self.responder.answer(), "run-1")
        self.assertLessEqual(self.responder.result.stat().st_size, 65536, "DjangoLux reads no larger document")
        return self._result()

    def test_long_logs_lose_their_oldest_lines_until_djangolux_can_read_the_result(self):
        lines = [json.dumps({"level": "info", "uri": f"/documents/{i}/", "msg": "handled"}) for i in range(1000)]
        logs = "\n".join(lines)[-60000:]
        shown = self._answer_with(logs=logs)["logs"]
        self.assertTrue(logs.endswith(shown))
        self.assertGreater(len(shown), 40000)
        self.assertTrue(shown.startswith('{"level"'), "cut at a line")

    def test_one_long_last_line_keeps_its_end(self):
        logs = "short\n" * 10 + "س" * 12000 + "end"
        shown = self._answer_with(logs=logs)["logs"]
        self.assertTrue(logs.endswith(shown))
        self.assertGreater(len(shown), 5000)

    def test_long_diffs_are_shortened_until_djangolux_can_read_the_result(self):
        diff = "".join(f'-      OLD_{i}: "value"\n' for i in range(1000))[:20000]
        repairs = [{"name": f"r{i}", "files": ["compose.yml"], "diff": diff, "note": ""} for i in range(4)]
        findings = [{"level": "warn", "name": "topology", "message": "repairs pending"}]
        result = self._answer_with(repairs=repairs, findings=findings)
        self.assertEqual(result["findings"], findings)
        self.assertEqual([repair["name"] for repair in result["repairs"]], ["r0", "r1", "r2", "r3"])
        for repair in result["repairs"]:
            self.assertTrue(diff.startswith(repair["diff"]))
            self.assertEqual("Diff shortened" in repair["note"], repair["diff"] != diff)

    def test_many_long_findings_are_shortened_until_djangolux_can_read_the_result(self):
        findings = [{"level": "warn", "name": f"finding-{i}", "message": "é" * 2000, "fix": "do it " * 300} for i in range(200)]
        shown = self._answer_with(findings=findings)["findings"]
        self.assertEqual([entry["name"] for entry in shown], [entry["name"] for entry in findings])
        self.assertTrue(all(entry["message"].endswith("…") for entry in shown))

    def test_a_result_that_fits_is_not_changed(self):
        logs = "line\n" * 100
        self.assertEqual(self._answer_with(logs=logs)["logs"], logs)

    def test_a_new_request_replaces_an_answer_that_could_not_be_written(self):
        self._request(token="run-1")
        with self._findings([]), patch("builtins.print"):
            with patch("composer.safe_files.shared_volume.os.fsync", side_effect=OSError("full")):
                self.responder.answer()
            self._request(token="run-2")
            self.assertEqual(self.responder.answer(), "run-2")
            self.assertEqual(self._result()["token"], "run-2")
            self._request(token="run-1")
            self.assertIsNone(self.responder.answer(), "run-1 already ran")

    def test_an_unknown_operation_is_refused_not_attempted(self):
        self._request(operation="restart-everything")
        self.assertEqual(self.responder.answer(), "run-1")
        self.assertIn("does not perform the operation", self._ack()["error"])
        self.assertEqual(self._result()["findings"], [])

    def test_a_handler_that_raises_becomes_an_error_not_a_crash(self):
        self._request()

        def boom(runtime, request):
            raise RuntimeError("docker exploded")

        with patch.dict("composer.ops.responder.HANDLERS", {"check": boom}):
            self.assertEqual(self.responder.answer(), "run-1")
        self.assertIn("docker exploded", self._ack()["error"])

    def test_a_handler_that_returns_nothing_usable_is_reported(self):
        self._request()
        with patch.dict("composer.ops.responder.HANDLERS", {"check": lambda runtime, request: None}):
            self.responder.answer()
        self.assertIn("no usable result", self._ack()["error"])

    def test_no_request_is_a_no_op(self):
        self.assertIsNone(self.responder.answer())
        self.assertFalse((self.state / "ops-result.json").exists())

    def test_the_watch_loop_never_dies_on_an_operation(self):
        self._request()
        with patch("composer.ops.OpsResponder.answer", side_effect=RuntimeError("boom")):
            self.runtime.maybe_answer_ops_request()  # must not raise

    def test_the_request_carries_no_command_surface(self):
        # Everything except the operation name is ignored: a request cannot
        # smuggle a command, a path or a flag into what runs.
        (self.state / "ops-request.json").write_text(json.dumps({
            "token": "run-9", "operation": "check",
            "command": ["rm", "-rf", "/"], "args": ["--fix"], "service": "db",
        }), encoding="utf-8")
        seen = []
        with patch.dict("composer.ops.responder.HANDLERS", {"check": lambda runtime, request: (seen.append(runtime), {"findings": []})[1]}):
            self.responder.answer()
        self.assertEqual(len(seen), 1)
        self.assertEqual(self._result()["operation"], "check")
        self.assertNotIn("command", self._result())


class FixPreviewAndApplyTests(unittest.TestCase):
    """The repair an operator confirms must be the repair that is written."""

    def setUp(self):
        self._tmp = TemporaryDirectory()
        self.state = Path(self._tmp.name)
        self.addCleanup(self._tmp.cleanup)
        self.runtime = WatchRuntime(_args(self.state / "image-update-request.json"))
        self.responder = OpsResponder(self.runtime)

    def _request(self, operation, token="run-1", **extra):
        payload = {"schema_version": 1, "token": token, "operation": operation}
        payload.update(extra)
        (self.state / "ops-request.json").write_text(json.dumps(payload), encoding="utf-8")

    def _ack(self):
        return json.loads((self.state / "ops-request.json.ack").read_text(encoding="utf-8"))

    def _result(self):
        return json.loads((self.state / "ops-result.json").read_text(encoding="utf-8"))

    def test_an_apply_without_a_preview_digest_is_refused(self):
        self._request("check-fix-apply")
        self.responder.answer()
        self.assertIn("previewed", self._ack()["error"])

    def test_an_apply_with_a_malformed_digest_is_refused(self):
        self._request("check-fix-apply", compose_digest="../../etc/passwd")
        self.responder.answer()
        self.assertIn("previewed", self._ack()["error"])

    def test_an_apply_whose_files_changed_since_the_preview_is_refused(self):
        from composer import ops as ops_module

        self._request("check-fix-apply", compose_digest="a" * 64)
        launcher = SimpleNamespace(
            active_compose_files=["compose.yml"], composer_version="1.6.0",
            compose_file=None, dev_mode=False,
            resolve_active_compose_files=lambda: None,
            collect_checkup=lambda args: ([], []),
        )
        with patch("composer.launcher.DockerComposeLauncher", return_value=launcher), \
             patch.object(ops_module.deployment_check, "compose_digest", return_value="b" * 64):
            self.responder.answer()
        self.assertIn("changed since the preview", self._ack()["error"])
        self.assertEqual(self._result()["findings"], [], "nothing was applied")

    def test_a_matching_digest_lets_the_repair_run(self):
        from composer import ops as ops_module

        self._request("check-fix-apply", compose_digest="c" * 64)
        applied = []
        launcher = SimpleNamespace(
            active_compose_files=["compose.yml"], composer_version="1.6.0",
            compose_file=None, dev_mode=False,
            resolve_active_compose_files=lambda: None,
            collect_checkup=lambda args: (applied.append(args.fix) or ([], [{"level": "ok", "name": "fix:resident-block", "message": "done"}])),
        )
        with patch("composer.launcher.DockerComposeLauncher", return_value=launcher), \
             patch("composer.executor_client.executor_configured", return_value=False), \
             patch.object(ops_module.deployment_check, "compose_digest", return_value="c" * 64):
            self.responder.answer()
        self.assertEqual(applied, [True], "the apply must run check --fix, not a dry run")
        self.assertEqual(self._ack()["error"], "")
        self.assertEqual(self._result()["repairs"][0]["name"], "fix:resident-block")

    def test_the_apply_is_delegated_to_the_executor_when_there_is_one(self):
        # Both resident services mount the project read-only; only the executor
        # can start a container that writes it.
        from composer import ops as ops_module

        self._request("check-fix-apply", compose_digest="d" * 64)
        launcher = SimpleNamespace(
            active_compose_files=["compose.yml"], composer_version="1.6.0",
            compose_file=None, dev_mode=False,
            resolve_active_compose_files=lambda: None,
            collect_checkup=lambda args: ([], []),
        )
        with patch("composer.launcher.DockerComposeLauncher", return_value=launcher), \
             patch.object(ops_module.deployment_check, "compose_digest", return_value="d" * 64), \
             patch("composer.executor_client.executor_configured", return_value=True), \
             patch("composer.executor_client.send_request", return_value={'state':'succeeded','report':{'findings':[], 'repairs':[]}}), \
             patch("composer.executor_client.run_operation", return_value=(0, "")) as delegated:
            self.responder.answer()
        self.assertEqual(delegated.call_args[0][0], "check_fix")
        self.assertEqual(delegated.call_args[0][1], {"compose_digest": "d" * 64})
        self.assertEqual(self._ack()["error"], "")

    def _apply(self, *, outcome=None, collected=([], []), check=None, lost=""):
        """The answer to an apply: by an executor that ends with ``outcome``, else in this process."""
        from composer import ops as ops_module
        from composer.executor_client import ExecutorClientError

        self.responder = type(self.responder)(self.responder.runtime)
        self._request("check-fix-apply", token=f"apply-{lost}", compose_digest="e" * 64)
        launcher = SimpleNamespace(
            active_compose_files=["compose.yml"], composer_version="1.14.0",
            compose_file=None, dev_mode=False,
            resolve_active_compose_files=lambda: None,
            collect_checkup=lambda args: collected,
        )
        with patch("composer.launcher.DockerComposeLauncher", return_value=launcher), \
             patch.object(ops_module.deployment_check, "compose_digest", return_value="e" * 64), \
             patch("composer.executor_client.executor_configured", return_value=outcome is not None), \
             patch("composer.executor_client.run_operation", return_value=outcome), \
             patch("composer.executor_client.send_request", return_value=check,
                   side_effect=ExecutorClientError(lost) if lost else None):
            self.responder.answer()
        return self._ack(), self._result()

    def test_repairs_that_worked_are_no_failure_while_a_finding_remains(self):
        left = {"level": "fail", "name": "image-floor", "message": "too old"}
        report = {"exit_code": 1, "findings": [left], "repairs": []}
        ack, result = self._apply(outcome=(4, "1 problem(s), 0 warning(s)."), check={"state": "succeeded", "report": report})
        self.assertEqual((ack["error"], result["error"]), ("", ""))
        self.assertEqual((result["operation"], result["findings"], result["exit_code"]), ("check-fix-apply", [left], 1))

    def test_an_executor_from_before_that_code_still_reports_a_failure(self):
        ack, _ = self._apply(outcome=(1, "1 problem(s), 0 warning(s)."))
        self.assertIn("1 problem(s)", ack["error"])

    def test_a_check_that_cannot_follow_the_repairs_does_not_hide_them(self):
        ack, _ = self._apply(outcome=(0, ""), check={"state": "failed", "detail": "no Docker"})
        self.assertIn("The repairs were applied", ack["error"])
        self.assertIn("no Docker", ack["error"])
        ack, _ = self._apply(outcome=(4, ""), lost="executor closed the connection")
        self.assertIn("The repairs were applied", ack["error"])
        self.assertIn("closed the connection", ack["error"])

    def test_without_an_executor_a_failed_or_refused_repair_is_an_error(self):
        failed = {"level": "fail", "name": "fix:recreate", "message": "web did not become healthy"}
        ack, _ = self._apply(collected=([], [failed]))
        self.assertIn("web did not become healthy", ack["error"])

    def test_without_an_executor_a_refused_run_is_an_error(self):
        refused = {"level": "fail", "name": "check-fix", "message": "Another Composer operation is running"}
        ack, _ = self._apply(collected=([refused], []))
        self.assertIn("Another Composer operation", ack["error"])

    def test_without_an_executor_a_remaining_finding_is_no_error(self):
        left = {"level": "fail", "name": "image-floor", "message": "too old"}
        ack, result = self._apply(collected=([left], [{"level": "ok", "name": "fix:labels", "message": "done"}]))
        self.assertEqual(ack["error"], "")
        self.assertEqual([entry["name"] for entry in result["findings"]], ["image-floor"])

    def test_a_failing_executor_apply_is_reported_not_swallowed(self):
        from composer import ops as ops_module

        self._request("check-fix-apply", compose_digest="e" * 64)
        launcher = SimpleNamespace(
            active_compose_files=["compose.yml"], composer_version="1.6.0",
            compose_file=None, dev_mode=False,
            resolve_active_compose_files=lambda: None,
            collect_checkup=lambda args: ([], []),
        )
        with patch("composer.launcher.DockerComposeLauncher", return_value=launcher), \
             patch.object(ops_module.deployment_check, "compose_digest", return_value="e" * 64), \
             patch("composer.executor_client.executor_configured", return_value=True), \
             patch("composer.executor_client.run_operation", return_value=(2, "executor said no")):
            self.responder.answer()
        self.assertIn("executor said no", self._ack()["error"])

    def test_a_preview_writes_nothing_and_carries_a_digest(self):
        self._request("check-fix-preview")
        launcher = SimpleNamespace(
            active_compose_files=[], _maintenance_compose_files=lambda: [], _compose_env_with_secrets=lambda: {}, composer_version="1.6.0",
            collect_checkup=lambda args: ([{"level": "fail", "name": "resident-commands", "message": "flat"}], []),
        )
        with patch("composer.launcher.DockerComposeLauncher", return_value=launcher), \
             patch("composer.agent_installer.enable_agent", return_value={"files": []}), \
             patch("composer.agent_installer.enable_executor", return_value={
                 "files": ["compose.yml"], "diff": "--- a/compose.yml\n+++ b/compose.yml\n+      - run\n"}), \
             patch("composer.agent_installer.enable_post_start_label", return_value={"files": []}), \
             patch("composer.agent_installer.migrate_dlux_updater", return_value={"files": []}), \
             patch("composer.agent_installer.normalize_restart_labels", return_value={"files": []}):
            self.responder.answer()
        result = self._result()
        self.assertEqual(len(result["repairs"]), 1, "the same repair must not be listed twice")
        self.assertIn("+      - run", result["repairs"][0]["diff"])
        self.assertEqual(len(result["compose_digest"]), 64)

    def test_a_transform_that_refuses_is_reported_not_raised(self):
        self._request("check-fix-preview")
        launcher = SimpleNamespace(
            active_compose_files=[], _maintenance_compose_files=lambda: [], _compose_env_with_secrets=lambda: {}, composer_version="1.6.0",
            collect_checkup=lambda args: ([], []),
        )
        with patch("composer.launcher.DockerComposeLauncher", return_value=launcher), \
             patch("composer.agent_installer.enable_agent", side_effect=RuntimeError("mixed topology")), \
             patch("composer.agent_installer.enable_executor", return_value={"files": []}), \
             patch("composer.agent_installer.enable_post_start_label", return_value={"files": []}), \
             patch("composer.agent_installer.migrate_dlux_updater", return_value={"files": []}), \
             patch("composer.agent_installer.normalize_restart_labels", return_value={"files": []}):
            self.responder.answer()
        self.assertEqual(self._ack()["error"], "")
        self.assertIn("mixed topology", self._result()["repairs"][0]["note"])

    def test_the_digest_follows_the_files(self):
        first = self.state / "compose.yml"
        first.write_text("services: {}\n", encoding="utf-8")
        launcher = SimpleNamespace(active_compose_files=[str(first)])
        before = compose_digest(launcher)
        first.write_text("services: {web: {}}\n", encoding="utf-8")
        self.assertNotEqual(before, compose_digest(launcher))


class CheckCarriesTheRepairPreviewTests(unittest.TestCase):
    """One operation answers "what is wrong" and "what would fix it"."""

    def setUp(self):
        self._tmp = TemporaryDirectory()
        self.state = Path(self._tmp.name)
        self.addCleanup(self._tmp.cleanup)
        self.runtime = WatchRuntime(_args(self.state / "image-update-request.json"))
        self.responder = OpsResponder(self.runtime)
        (self.state / "ops-request.json").write_text(
            json.dumps({"schema_version": 1, "token": "run-1", "operation": "check"}), encoding="utf-8")

    def _answer(self, repairs_diff="--- a/compose.yml\n+++ b/compose.yml\n+      - run\n"):
        launcher = SimpleNamespace(
            active_compose_files=[], _maintenance_compose_files=lambda: [], _compose_env_with_secrets=lambda: {}, composer_version="1.5.2",
            collect_checkup=lambda args: ([{"level": "fail", "name": "resident-commands", "message": "flat"}], []),
        )
        with patch("composer.launcher.DockerComposeLauncher", return_value=launcher), \
             patch("composer.agent_installer.enable_agent", return_value={"files": ["compose.yml"], "diff": repairs_diff}), \
             patch("composer.agent_installer.enable_executor", return_value={"files": []}), \
             patch("composer.agent_installer.enable_post_start_label", return_value={"files": []}), \
             patch("composer.agent_installer.migrate_dlux_updater", return_value={"files": []}), \
             patch("composer.agent_installer.normalize_restart_labels", return_value={"files": []}):
            self.responder.answer()
        return json.loads((self.state / "ops-result.json").read_text(encoding="utf-8"))

    def test_the_check_returns_findings_and_the_repairs_together(self):
        result = self._answer()
        self.assertEqual(result["findings"][0]["name"], "resident-commands")
        self.assertIn("+      - run", result["repairs"][0]["diff"])
        self.assertEqual(len(result["compose_digest"]), 64, "the apply needs this digest")

    def test_a_clean_stack_offers_no_repairs(self):
        launcher = SimpleNamespace(
            active_compose_files=[], _maintenance_compose_files=lambda: [], _compose_env_with_secrets=lambda: {}, composer_version="1.5.2",
            collect_checkup=lambda args: ([{"level": "ok", "name": "docker", "message": "fine"}], []),
        )
        with patch("composer.launcher.DockerComposeLauncher", return_value=launcher), \
             patch("composer.agent_installer.enable_agent", return_value={"files": []}), \
             patch("composer.agent_installer.enable_executor", return_value={"files": []}), \
             patch("composer.agent_installer.enable_post_start_label", return_value={"files": []}), \
             patch("composer.agent_installer.migrate_dlux_updater", return_value={"files": []}), \
             patch("composer.agent_installer.normalize_restart_labels", return_value={"files": []}):
            self.responder.answer()
        result = json.loads((self.state / "ops-result.json").read_text(encoding="utf-8"))
        self.assertEqual(result["repairs"], [])


class ResidentUpdateTests(unittest.TestCase):
    """Updating the pair ends this process; the helper answers the run."""

    def setUp(self):
        self._tmp = TemporaryDirectory()
        self.state = Path(self._tmp.name)
        self.addCleanup(self._tmp.cleanup)
        self.runtime = WatchRuntime(_args(self.state / "image-update-request.json"))
        self.responder = OpsResponder(self.runtime)
        (self.state / "ops-request.json").write_text(
            json.dumps({"schema_version": 1, "token": "run-7", "operation": "agent-update"}), encoding="utf-8")
        # Every update first asks the registry whether there is one; pin that
        # answer so no test here reaches the network for it.
        published = patch("composer.registry.remote_image_version", return_value="99.0.0")
        published.start()
        self.addCleanup(published.stop)

    def test_the_update_is_delegated_and_left_unacked(self):
        with patch("composer.executor_client.executor_configured", return_value=True), \
             patch("composer.executor_client.run_operation", return_value=(0, "")) as delegated:
            self.assertEqual(self.responder.answer(), "run-7")
        self.assertEqual(delegated.call_args[0][0], "agent_update")
        self.assertEqual(delegated.call_args[0][1], {"token": "run-7"})
        # The helper writes the ack after it has recreated this container.
        self.assertFalse((self.state / "ops-request.json.ack").exists())

    def test_the_request_is_taken_off_the_volume_for_the_helper(self):
        # The update recreates this container. Whatever agent comes up next must
        # not find the request still pending and answer it — a 1.5.1 agent did
        # exactly that on the first live run, replying "does not perform the
        # operation" over a run that was proceeding normally.
        with patch("composer.executor_client.executor_configured", return_value=True), \
             patch("composer.executor_client.run_operation", return_value=(0, "")):
            self.responder.answer()
        self.assertFalse((self.state / "ops-request.json").exists())
        restarted = OpsResponder(WatchRuntime(_args(self.state / "image-update-request.json")))
        self.assertIsNone(restarted.pending(), "a fresh agent must find nothing to answer")

    def test_a_refused_update_leaves_the_request_alone(self):
        with patch("composer.executor_client.executor_configured", return_value=False):
            self.responder.answer()
        self.assertTrue((self.state / "ops-request.json").exists())

    def test_it_is_not_started_twice_while_the_helper_runs(self):
        with patch("composer.executor_client.executor_configured", return_value=True), \
             patch("composer.executor_client.run_operation", return_value=(0, "")) as delegated:
            self.responder.answer()
            self.responder.answer()
        self.assertEqual(delegated.call_count, 1)

    def test_a_stack_without_an_executor_is_told_to_use_the_host(self):
        with patch("composer.executor_client.executor_configured", return_value=False):
            self.responder.answer()
        ack = json.loads((self.state / "ops-request.json.ack").read_text(encoding="utf-8"))
        self.assertIn("./start.sh agent update", ack["error"])

    def test_a_delegation_failure_is_reported(self):
        with patch("composer.executor_client.executor_configured", return_value=True), \
             patch("composer.executor_client.run_operation", return_value=(1, "executor is down")):
            self.responder.answer()
        ack = json.loads((self.state / "ops-request.json.ack").read_text(encoding="utf-8"))
        self.assertIn("executor is down", ack["error"])


class ResidentCheckTests(unittest.TestCase):
    """`agent-check` answers "is there one?" without touching the deployment."""

    def setUp(self):
        self._tmp = TemporaryDirectory()
        self.state = Path(self._tmp.name)
        self.addCleanup(self._tmp.cleanup)
        self.runtime = WatchRuntime(_args(self.state / "image-update-request.json"))
        self.responder = OpsResponder(self.runtime)
        (self.state / "ops-request.json").write_text(
            json.dumps({"schema_version": 1, "token": "run-9", "operation": "agent-check"}), encoding="utf-8")

    def _answer(self, published, current="1.5.2", labels=None):
        # A fresh token each time: one responder answers a token once, so a
        # second question asked under the first would read the first's answer.
        token = f"run-{uuid.uuid4().hex[:8]}"
        (self.state / "ops-request.json").write_text(
            json.dumps({"schema_version": 1, "token": token, "operation": "agent-check"}), encoding="utf-8")
        with patch("composer.registry.remote_image_version", return_value=published), \
             patch("composer.registry.remote_image_labels", return_value=labels) as self.label_reads, \
             patch("composer.version.read_composer_version", return_value=current):
            self.responder.answer()
        return json.loads((self.state / "ops-result.json").read_text(encoding="utf-8"))

    @staticmethod
    def _label(manifest):
        import base64
        raw = json.dumps(manifest, separators=(",", ":")).encode()
        return {"org.dlux.composer.release-manifest": "base64:" + base64.urlsafe_b64encode(raw).decode()}

    def test_the_resident_reports_its_own_notes(self):
        notes = self._answer("1.5.2")["resident"]["notes"]
        own = json.loads((Path(__file__).resolve().parent.parent / "release-manifest.json").read_text(encoding="utf-8"))
        self.assertEqual(notes.get("version"), own["version"])
        self.assertEqual(notes.get("summary"), own["summary"][:1000])

    def test_an_offered_update_carries_its_notes_from_the_image_label(self):
        labels = self._label({"schema_version": 1, "version": "1.6.0", "summary": "S", "highlights": ["a", "", 7, "b"],
                              "release_url": "https://github.com/debeski/composer/releases/tag/v1.6.0", "extra": "x"})
        resident = self._answer("1.6.0", labels=labels)["resident"]
        self.assertEqual(resident["published_notes"], {
            "version": "1.6.0", "summary": "S", "highlights": ["a", "b"],
            "release_url": "https://github.com/debeski/composer/releases/tag/v1.6.0"})
        self.assertEqual(self.label_reads.call_args.args[0].rsplit(":", 1)[1], "v1.6.0")

    def test_notes_of_another_version_or_unreadable_labels_are_dropped(self):
        other = self._label({"schema_version": 1, "version": "1.5.9", "summary": "older"})
        self.assertEqual(self._answer("1.6.0", labels=other)["resident"]["published_notes"], {})
        self.assertEqual(self._answer("1.6.0", labels={"org.dlux.composer.release-manifest": "base64:%%%"})["resident"]["published_notes"], {})
        self.assertEqual(self._answer("1.6.0", labels=None)["resident"]["published_notes"], {})

    def test_no_update_reads_no_label(self):
        self.assertEqual(self._answer("1.5.2")["resident"]["published_notes"], {})
        self.label_reads.assert_not_called()

    def test_a_newer_published_version_is_an_available_update(self):
        result = self._answer("1.6.0")
        self.assertTrue(result["resident"]["update_available"])
        self.assertEqual(result["resident"]["published_version"], "1.6.0")
        self.assertEqual(result["exit_code"], 0, "a pending update is news, not a failure")

    def test_the_same_version_is_not_an_update(self):
        self.assertFalse(self._answer("1.5.2")["resident"]["update_available"])

    def test_an_older_published_version_is_not_an_update(self):
        # A pin or a channel switch can leave the resident pair AHEAD of the tag.
        self.assertFalse(self._answer("1.5.1")["resident"]["update_available"])

    def test_prereleases_order_by_pep440_not_by_string(self):
        self.assertFalse(self._answer("1.5.2b1")["resident"]["update_available"])
        self.assertTrue(self._answer("1.5.3b1")["resident"]["update_available"])

    def test_a_pair_ahead_of_its_channel_is_not_called_current(self):
        # A pin, or a channel switched after an update, leaves the resident pair
        # ahead of the tag; calling that "the channel's current version" is false.
        message = self._answer("1.5.1")["findings"][0]["message"]
        self.assertIn("channel publishes 1.5.1", message)
        self.assertNotIn("current version", message)

    def test_a_registry_it_cannot_read_is_unknown_not_latest(self):
        resident = self._answer(None)["resident"]
        self.assertFalse(resident["checked"])
        self.assertFalse(resident["update_available"], "unknown must never be offered as an update")

    def test_nothing_is_run_against_the_deployment(self):
        with patch("composer.executor_client.run_operation") as delegated, \
             patch("composer.registry.remote_image_labels", return_value=None), \
             patch("composer.registry.remote_image_version", return_value="1.6.0"):
            self.responder.answer()
        delegated.assert_not_called()


class ResidentUpToDateTests(unittest.TestCase):
    """An update with nothing to update is refused before the executor runs."""

    def setUp(self):
        self._tmp = TemporaryDirectory()
        self.state = Path(self._tmp.name)
        self.addCleanup(self._tmp.cleanup)
        self.responder = OpsResponder(WatchRuntime(_args(self.state / "image-update-request.json")))
        (self.state / "ops-request.json").write_text(
            json.dumps({"schema_version": 1, "token": "run-8", "operation": "agent-update"}), encoding="utf-8")

    def test_an_up_to_date_pair_is_not_recreated(self):
        with patch("composer.version.read_composer_version", return_value="1.5.2"), \
             patch("composer.registry.remote_image_version", return_value="1.5.2"), \
             patch("composer.executor_client.executor_configured", return_value=True), \
             patch("composer.executor_client.run_operation") as delegated:
            self.responder.answer()
        delegated.assert_not_called()
        ack = json.loads((self.state / "ops-request.json.ack").read_text(encoding="utf-8"))
        self.assertIn("Nothing to update", ack["error"])

    def test_a_pair_ahead_of_its_channel_is_not_moved_back(self):
        # The live proof's pair ran 1.11.0b1 while the beta tag still named 1.10.4.
        with patch("composer.version.read_composer_version", return_value="1.11.0b1"), \
             patch("composer.registry.remote_image_version", return_value="1.10.4"), \
             patch("composer.executor_client.executor_configured", return_value=True), \
             patch("composer.executor_client.run_operation") as delegated:
            self.responder.answer()
        delegated.assert_not_called()
        ack = json.loads((self.state / "ops-request.json.ack").read_text(encoding="utf-8"))
        self.assertIn("never moves the pair backwards", ack["error"])
        self.assertNotIn("current version", ack["error"])

    def test_an_unreadable_registry_does_not_block_the_update(self):
        # Refusing here would strand a deployment whose registry is unreachable
        # but whose pair genuinely needs replacing.
        with patch("composer.registry.remote_image_version", return_value=None), \
             patch("composer.executor_client.executor_configured", return_value=True), \
             patch("composer.executor_client.run_operation", return_value=(0, "")) as delegated:
            self.responder.answer()
        delegated.assert_called_once()


class HelperScriptTests(unittest.TestCase):
    """The helper's script is source for a CHILD process, not for this file.

    Written as a plain string, `"\\n"` became a real newline inside a Python
    string literal, and the helper died with a SyntaxError *after* updating the
    pair — so the run it was supposed to answer hung until its timeout.
    """

    def test_the_script_is_valid_python_for_the_child(self):
        import ast

        from composer.executor_ops import _AGENT_UPDATE_SCRIPT as script

        body = script.split("<<'PY" + "EOF'", 1)[1].rsplit("PY" + "EOF", 1)[0]
        ast.parse(body)

    def test_the_child_writes_both_documents_under_the_token(self):
        from composer.executor_ops import _AGENT_UPDATE_SCRIPT as script

        body = script.split("<<'PY" + "EOF'", 1)[1].rsplit("PY" + "EOF", 1)[0]
        self.assertIn('state = "/opt/dlux-runtime/state"', body)
        with TemporaryDirectory() as state:
            child = body.replace("/opt/dlux-runtime/state", state)
            done = subprocess.run([sys.executable, "-", "run-1", "3"], input=child, capture_output=True, text=True,
                                  cwd=Path(__file__).resolve().parent.parent)
            self.assertEqual(done.returncode, 0, done.stderr)
            self.assertEqual(sorted(os.listdir(state)), ["ops-request.json.ack", "ops-result.json"])
            for name in os.listdir(state):
                document = json.loads((Path(state) / name).read_text(encoding="utf-8"))
                self.assertEqual((document["token"], document["exit_code"], document["operation"]), ("run-1", 3, "agent-update"))
                self.assertIn("exit 3", document["error"])


class ResultTrimmingTests(unittest.TestCase):
    def test_findings_are_bounded(self):
        trimmed = _trim([{"level": "ok", "name": f"n{i}", "message": "m"} for i in range(MAX_FINDINGS + 50)])
        self.assertEqual(len(trimmed), MAX_FINDINGS)

    def test_a_long_message_is_cut(self):
        trimmed = _trim([{"level": "ok", "name": "x", "message": "m" * 5000}])
        self.assertLessEqual(len(trimmed[0]["message"]), 2000)

    def test_non_dict_entries_are_dropped(self):
        self.assertEqual(_trim(["nope", None, 3]), [])

    def test_a_secret_in_a_message_is_redacted(self):
        trimmed = _trim([{"level": "fail", "name": "secrets", "message": "POSTGRES_PASSWORD=hunter2 leaked"}])
        self.assertNotIn("hunter2", trimmed[0]["message"])


if __name__ == "__main__":
    unittest.main()


class MaintenanceRepairPreviewTests(unittest.TestCase):
    """The page move is a `check --fix` repair, so the preview has to show it too."""

    def setUp(self):
        from composer.maintenance_migration import CADDYFILE

        self._tmp = TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.cwd = os.getcwd()
        os.chdir(self._tmp.name)
        self.addCleanup(os.chdir, self.cwd)
        legacy = Path(__file__).resolve().parent / "fixtures" / "legacy-proxy"
        Path(".proxy").mkdir()
        Path("compose.yml").write_text((legacy / "compose.yml").read_text(encoding="utf-8"), encoding="utf-8")
        CADDYFILE.write_text((legacy / "Caddyfile").read_text(encoding="utf-8"), encoding="utf-8")
        self.launcher = SimpleNamespace(
            active_compose_files=["compose.yml"], _maintenance_compose_files=lambda: ["compose.yml"],
            _stack_on_dlux=lambda floor: False, _compose_env_with_secrets=lambda: {},
        )

    def test_dlux_key_is_previewed_from_djangolux_1_19_on(self):
        from composer.ops import _dlux_key_repair

        self.assertEqual(_dlux_key_repair(self.launcher), [])
        self.launcher._stack_on_dlux = lambda floor: floor <= (1, 19, 0)
        (repair,) = _dlux_key_repair(self.launcher)
        self.assertEqual(repair["files"], ["compose.yml"])
        self.assertIn("DLUX_KEY: ${DLUX_KEY:-}", repair["diff"])
        self.assertIn("only by './start.sh check --fix' at a terminal", repair["note"])

    def test_a_legacy_stack_previews_the_page_move(self):
        from composer.ops import _dry_run_repairs

        with patch("composer.agent_installer.enable_agent", return_value={"files": []}), \
                patch("composer.agent_installer.enable_executor", return_value={"files": []}), \
                patch("composer.agent_installer.enable_post_start_label", return_value={"files": []}), \
                patch("composer.agent_installer.migrate_dlux_updater", return_value={"files": []}), \
                patch("composer.agent_installer.normalize_restart_labels", return_value={"files": []}):
            repairs, digest = _dry_run_repairs(self.launcher, SimpleNamespace(file=None))
        # The fixture's redis still keeps an append-only file, so the rewrite to snapshots is previewed too.
        self.assertEqual([r["name"] for r in repairs], [
            "maintenance-page", "front-proxy", "relay-env", "update-policy", "admin-pass-default", "redis-persistence",
        ])
        self.assertEqual(repairs[4]["files"], ["compose.yml"])
        self.assertIn("-      ADMIN_PASS: ${ADMIN_PASS:-admin}\n+      ADMIN_PASS: ${ADMIN_PASS:-}\n", repairs[4]["diff"])
        self.assertEqual(repairs[0]["files"], [".proxy/Caddyfile", "compose.yml"])
        self.assertIn("/_dlux/maintenance/", repairs[0]["diff"])
        self.assertEqual(repairs[1]["files"], [".proxy/Caddyfile", "compose.yml"])
        self.assertIn("+\t\ttrusted_proxies static {$DLUX_FRONT_PROXY:private_ranges}", repairs[1]["diff"])
        self.assertEqual(repairs[2]["files"], ["compose.yml"])
        self.assertIn('+  SMTP_RELAY_HOST: "${SMTP_RELAY_HOST:-smtp.gmail.com}"', repairs[2]["diff"])
        self.assertIn("+  SMTP_RELAY_PASSWORD_SET: ", repairs[2]["diff"])
        self.assertIn('-      SMTP_RELAY_USER: "${SMTP_RELAY_USER:-}"', repairs[2]["diff"])
        self.assertEqual(digest, compose_digest(self.launcher))

    def test_editing_the_caddyfile_after_the_preview_changes_the_digest(self):
        from composer.maintenance_migration import CADDYFILE

        before = compose_digest(self.launcher)
        CADDYFILE.write_text(CADDYFILE.read_text(encoding="utf-8") + "# edited\n", encoding="utf-8")
        self.assertNotEqual(compose_digest(self.launcher), before, "an apply would refuse the stale preview")

