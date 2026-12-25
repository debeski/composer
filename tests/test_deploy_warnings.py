"""A run's warnings reach the terminal and the console log however the run ends."""

import contextlib
import io
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from composer import check_lock
from composer.launcher import DockerComposeLauncher

SERVICES = ["web", "composer-agent"]
MODEL = {"services": {"web": {"image": "app:1"}, "composer-agent": {"image": "debeski/composer:latest"}}}
OK = (True, "")


class DeployWarningTests(unittest.TestCase):
    """The resident pair on a moving tag is the warning; `pull`, `restart` and failed runs kept it to themselves."""

    def _run(self, *argv, fails="", killed=False):
        """The real run with Docker's answers replaced: ``(exit code, terminal, console log)``."""
        def services(launcher, silent=False):
            launcher.services = list(SERVICES)
            return True

        started = (fails != "up", "", "boom")
        answers = {
            "resolve_secrets": OK, "update_service_states": True, "pull_images": (True, "", ""),
            "restart_containers": started, "launch_containers": started, "confirm_stable": OK,
            "monitor_health": (fails != "health", "web is unhealthy" if fails == "health" else ""),
            "run_post_start_hooks": OK, "start_failure": "boom", "keep_site_reachable": "", "record_deployed_release": None,
            "preflight_version_gate": OK, "downgrade_guard": OK, "run_pre_check": OK, "ask_first_admin": None,
            "prepare_app_data": OK, "clear_interrupted_recreates": None, "leave_out_ocr_without_engine": [],
            "warn_orphan_containers": None, "ensure_edge_proxy": ([], ""), "no_admin_notice": [],
            "get_compose_ps_entries": (True, [], ""), "run_command": (False, "", ""), "restore_resident_pin": "",
            "compose_config_json": MODEL,
        }
        launcher, out, code = DockerComposeLauncher(), io.StringIO(), 0
        previous = os.getcwd()
        with tempfile.TemporaryDirectory() as folder, contextlib.ExitStack() as stack:
            os.chdir(folder)
            stack.callback(os.chdir, previous)
            Path("compose.yml").write_text(
                "services:\n  web:\n    image: app:1\n  composer-agent:\n    image: debeski/composer:latest\n")
            if killed:
                lock = Path(check_lock.LOCK_PATH)
                lock.parent.mkdir(parents=True)
                lock.write_text(json.dumps({"pid": 999999, "host": "gone", "command": "composer update"}))
            stack.enter_context(patch.dict(os.environ, {
                "COMPOSER_STATUS_FILE": f"{folder}/status.json", "COMPOSER_LOG_FILE": f"{folder}/log.txt",
                "COMPOSER_POST_CHECK": "off",
            }))
            stack.enter_context(patch("sys.argv", ["composer", *argv]))
            stack.enter_context(patch.object(DockerComposeLauncher, "discover_services", services))
            for name, answer in answers.items():
                stack.enter_context(patch.object(DockerComposeLauncher, name, return_value=answer))
            stack.enter_context(contextlib.redirect_stdout(out))
            stack.enter_context(contextlib.redirect_stderr(out))
            try:
                launcher.run()
            except SystemExit as exc:
                code = exc.code or 0
            log = Path("log.txt").read_text() if Path("log.txt").exists() else ""
        return code, out.getvalue(), log

    def test_every_end_shows_the_warnings_below_the_last_screen(self):
        for argv, fails, exits in ((["pull"], "", 0), (["update"], "", 0), (["update"], "up", 1), (["update"], "health", 1)):
            with self.subTest(argv=argv, fails=fails):
                code, shown, log = self._run(*argv, fails=fails)
                self.assertEqual(code, exits, shown)
                last = [line for line in shown.splitlines() if line.strip()][-1]
                self.assertTrue(last.startswith("⚠ ") and "composer-agent" in last, shown)
                self.assertEqual(log.count("WARNING:"), 1, log)

    def test_a_killed_run_is_named_by_the_next_and_the_text_is_true_for_it(self):
        code, shown, _log = self._run("restart", killed=True)
        self.assertEqual(code, 0, shown)
        self.assertIn("'composer update'", shown)
        self.assertIn("Run './start.sh' to deploy every service again.", shown)
        self.assertNotIn("This run deploys", shown)
        self.assertIn("This run deploys every service again.", self._run(fails="up", killed=True)[1])

    def test_a_stop_after_a_killed_run_says_nothing(self):
        self.assertNotIn("⚠", self._run("stop", killed=True)[1])


if __name__ == "__main__":
    unittest.main()
