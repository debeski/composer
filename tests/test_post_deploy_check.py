import os
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from io import StringIO
from unittest.mock import patch

from composer import post_check
from composer.cli import parse_update_args, parse_watch_args
from composer.constants import SERVICE_HEALTHY
from composer.launcher import DockerComposeLauncher
from composer.watcher import WatchRuntime


class ResolveTests(unittest.TestCase):
    def test_off_unless_asked_for(self):
        self.assertEqual(post_check.resolve(None, {}), post_check.OFF)
        self.assertEqual(post_check.resolve(None, {post_check.ENV_KEY: "  "}), post_check.OFF)

    def test_the_variable_names_the_mode(self):
        for raw, mode in (("report", "report"), ("FIX", "fix"), (" off ", "off")):
            self.assertEqual(post_check.resolve(None, {post_check.ENV_KEY: raw}), mode)

    def test_a_flag_beats_the_variable(self):
        environ = {post_check.ENV_KEY: "fix"}
        self.assertEqual(post_check.resolve("report", environ), "report")
        self.assertEqual(post_check.resolve("off", environ), "off")
        self.assertEqual(post_check.resolve("fix", {post_check.ENV_KEY: "bogus"}), "fix")

    def test_an_unknown_value_is_refused(self):
        for raw in ("1", "true", "yes", "check"):
            with self.assertRaises(post_check.PostCheckError) as caught:
                post_check.resolve(None, {post_check.ENV_KEY: raw})
            self.assertIn("nothing was deployed", str(caught.exception))

    def test_the_resident_pair_ignores_the_variable(self):
        for marker in post_check.RESIDENT_MARKERS:
            environ = {post_check.ENV_KEY: "fix", marker: "1"}
            self.assertEqual(post_check.resolve(None, environ), post_check.OFF)
        self.assertEqual(
            post_check.resolve(None, {post_check.ENV_KEY: "bogus", "COMPOSER_OPERATION_ID": "op"}),
            post_check.OFF,
        )


class RunTests(unittest.TestCase):
    def _run(self, mode="report", code=0, *, error=None, **kwargs):
        calls = []

        def runner(argv, env):
            calls.append((argv, env))
            if error is not None:
                raise error
            return code

        out, err = StringIO(), StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            status = post_check.run(
                mode, runner=runner, environ={post_check.ENV_KEY: mode, "KEEP": "1"}, **kwargs
            )
        return status, calls, out.getvalue(), err.getvalue()

    def test_report_runs_a_plain_check(self):
        status, calls, out, _ = self._run("report", 0)
        self.assertEqual(status, 0)
        self.assertEqual(calls[0][0], [sys.executable, "-m", "composer", "check"])
        self.assertIn("report only", out)
        self.assertIn("passed", out)

    def test_fix_runs_check_fix_without_questions(self):
        _, calls, out, _ = self._run("fix", 0, compose_file="compose.prod.yml", dev=True)
        self.assertEqual(
            calls[0][0],
            [sys.executable, "-m", "composer", "check", "-f", "compose.prod.yml", "-d", "--fix", "-y"],
        )
        self.assertIn("check --fix -y", out)

    def test_the_check_does_not_inherit_the_opt_in(self):
        _, calls, _, _ = self._run("report", 0)
        env = calls[0][1]
        self.assertNotIn(post_check.ENV_KEY, env)
        self.assertEqual(env["KEEP"], "1")

    def test_a_failing_check_exits_3(self):
        status, _, _, err = self._run("report", 1)
        self.assertEqual(status, post_check.EXIT_CHECK_FAILED)
        self.assertIn("the deploy is up and healthy", err)
        status, _, _, err = self._run("fix", 1)
        self.assertEqual(status, 3)
        self.assertIn("after the repairs", err)

    def test_a_check_that_cannot_start_exits_3(self):
        status, _, _, err = self._run("report", error=FileNotFoundError(2, "No such file or directory"))
        self.assertEqual(status, 3)
        self.assertIn("could not start", err)

    def test_an_interrupted_check_exits_130(self):
        self.assertEqual(self._run("report", 130)[0], 130)
        self.assertEqual(self._run("report", error=KeyboardInterrupt())[0], 130)


class FlagTests(unittest.TestCase):
    def test_update_takes_the_flags_beside_services(self):
        args = parse_update_args(["--post-check", "web", "worker"])
        self.assertEqual((args.post_check, args.service), ("report", ["web", "worker"]))
        self.assertEqual(parse_update_args(["--post-check-fix"]).post_check, "fix")
        self.assertEqual(parse_update_args(["--no-post-check"]).post_check, "off")
        self.assertIsNone(parse_update_args([]).post_check)

    def test_the_flags_exclude_each_other(self):
        with redirect_stderr(StringIO()), self.assertRaises(SystemExit):
            parse_update_args(["--post-check", "--post-check-fix"])


def _deploy(launcher, argv, *, health=(True, ""), environ=None, check_code=0):
    """Drive ``DockerComposeLauncher.run`` with Docker stubbed; returns (exit code, post-check calls)."""
    launcher.extract_config = lambda: None
    launcher.services = ["web", "worker"]

    def discover_services(silent=False):
        launcher.service_state = {s: SERVICE_HEALTHY for s in launcher.services}
        return True

    launcher.discover_services = discover_services
    launcher.update_service_states = lambda: True
    launcher.resolve_secrets = lambda: (True, "")
    launcher.render = lambda *args, **kwargs: None
    launcher.write_status = lambda status, error=None: None
    launcher.prepare_app_data = lambda services=None: (True, "")
    launcher.downgrade_guard = lambda: (True, "")
    launcher.record_deployed_release = lambda: None
    launcher.ensure_edge_proxy = lambda: ([], "")
    launcher.confirm_stable = lambda: (True, "")
    launcher.hold_unpinned_resident_pair = lambda: []
    launcher.hold_older_resident_tag = lambda: []
    launcher.pull_images = lambda: (True, "", "")
    launcher.preflight_version_gate = lambda: (True, "")
    launcher.launched = []
    launcher.launch_containers = lambda: (launcher.launched.append(True) or (True, "", ""))
    launcher.monitor_health = lambda: health
    launcher.run_post_start_hooks = lambda: (True, "")
    calls = []

    def fake_run(mode, compose_file=None, dev=False):
        calls.append({"mode": mode, "file": compose_file, "dev": dev,
                      "locked": getattr(launcher, "_lock_stack", None) is not None})
        return check_code

    code = 0
    with patch("sys.argv", ["composer", *argv]), patch("composer.launcher.pipeline.install_hangup_guard"), \
            patch.dict(os.environ, environ or {}, clear=False), \
            patch("composer.launcher.pipeline.post_check.run", fake_run), \
            redirect_stdout(StringIO()), redirect_stderr(StringIO()):
        try:
            launcher.run()
        except SystemExit as exc:
            code = exc.code
    return code, calls


class DeployTests(unittest.TestCase):
    def setUp(self):
        self._cwd = os.getcwd()
        self._tmp = tempfile.TemporaryDirectory()
        os.chdir(self._tmp.name)
        self.addCleanup(self._restore)
        self._env = patch.dict(os.environ, {})
        self._env.start()
        self.addCleanup(self._env.stop)
        for key in (post_check.ENV_KEY, *post_check.RESIDENT_MARKERS):
            os.environ.pop(key, None)

    def _restore(self):
        os.chdir(self._cwd)
        self._tmp.cleanup()

    def test_a_deploy_runs_no_check_unless_asked(self):
        code, calls = _deploy(DockerComposeLauncher(), [])
        self.assertEqual((code, calls), (0, []))

    def test_post_check_runs_after_a_healthy_deploy_and_the_lock_is_released(self):
        code, calls = _deploy(DockerComposeLauncher(), ["--post-check"])
        self.assertEqual(code, 0)
        self.assertEqual(calls, [{"mode": "report", "file": None, "dev": False, "locked": False}])

    def test_a_failing_check_fails_the_run_with_3(self):
        code, calls = _deploy(DockerComposeLauncher(), ["--post-check"], check_code=3)
        self.assertEqual(code, 3)
        self.assertEqual(len(calls), 1)

    def test_an_unhealthy_deploy_runs_no_check(self):
        code, calls = _deploy(DockerComposeLauncher(), ["--post-check"], health=(False, "worker failed"))
        self.assertEqual((code, calls), (1, []))

    def test_update_passes_fix_and_the_compose_selection(self):
        code, calls = _deploy(DockerComposeLauncher(), ["update", "--post-check-fix", "-d"])
        self.assertEqual(code, 0)
        self.assertEqual(calls, [{"mode": "fix", "file": None, "dev": True, "locked": False}])

    def test_the_variable_opts_in_and_the_flag_opts_out(self):
        _, calls = _deploy(DockerComposeLauncher(), ["update"], environ={post_check.ENV_KEY: "report"})
        self.assertEqual([call["mode"] for call in calls], ["report"])
        _, calls = _deploy(DockerComposeLauncher(), ["--no-post-check"], environ={post_check.ENV_KEY: "fix"})
        self.assertEqual(calls, [])

    def test_an_unknown_value_stops_before_anything_is_deployed(self):
        launcher = DockerComposeLauncher()
        code, calls = _deploy(launcher, [], environ={post_check.ENV_KEY: "yes"})
        self.assertEqual((code, calls, launcher.launched), (2, [], []))

    def test_an_agent_requested_update_never_checks(self):
        _, calls = _deploy(
            DockerComposeLauncher(), ["update"],
            environ={post_check.ENV_KEY: "fix", "COMPOSER_OPERATION_ID": "op-1"},
        )
        self.assertEqual(calls, [])

    def test_restart_stop_pull_and_agent_update_ignore_the_variable(self):
        for attribute, value in (("restart_mode", True), ("down_mode", True),
                                 ("pull_only_mode", True), ("pin_resident", {})):
            launcher = DockerComposeLauncher()
            setattr(launcher, attribute, value)
            with patch.dict(os.environ, {post_check.ENV_KEY: "bogus"}):
                launcher.resolve_post_check()
            self.assertEqual(launcher.post_check_mode, post_check.OFF)


class WatcherTests(unittest.TestCase):
    def test_the_resident_updater_drops_the_opt_in(self):
        with tempfile.TemporaryDirectory() as root, \
                patch.dict(os.environ, {post_check.ENV_KEY: "fix"}):
            watch = WatchRuntime(parse_watch_args(["--trigger-file", os.path.join(root, "update-request.json")]))
        self.assertNotIn(post_check.ENV_KEY, watch.env)


if __name__ == "__main__":
    unittest.main()
