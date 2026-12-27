"""Wheels an older composer-agent left in its container: found by `check`, cleared by `check --fix`."""
import os
import subprocess
import sys
import time
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import patch

from composer import agent_temp
from composer.checkup import OK, WARN
from composer.launcher import DockerComposeLauncher

from tests.test_check_round2 import _FixRun, _in

PAIR = ["composer-agent", "composer-executor"]


def _rows(*services, state="running"):
    return [{"service": name, "id": f"id-{name}", "state": state} for name in services]


class ProbeTests(unittest.TestCase):
    """The script itself, run as it would be in the container."""

    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.temp = Path(tmp.name)

    def _folder(self, name, *, age=7200, size=1000):
        folder = self.temp / name
        folder.mkdir()
        (folder / "django_lux-1.8.0-py3-none-any.whl").write_bytes(b"x" * size)
        os.utime(folder, (time.time() - age,) * 2)

    def _run(self):
        def run(argv, timeout=None):
            self.assertEqual(argv[:4], ["docker", "exec", "cid", "python"])
            done = subprocess.run([sys.executable, *argv[4:]], capture_output=True, text=True,
                                  env={**os.environ, "TMPDIR": str(self.temp)})
            return done.returncode == 0, done.stdout, done.stderr

        return agent_temp.leftovers(run, "cid")

    def test_counts_only_old_check_folders_and_changes_nothing(self):
        self._folder("composer-dlux-check-a")
        self._folder("composer-dlux-check-b", size=500)
        self._folder("composer-dlux-check-running", age=5)
        self._folder("composer-dlux-path-c")
        self._folder("somebody-else")
        (self.temp / "composer-dlux-check-link").symlink_to(self.temp / "somebody-else")
        before = sorted(os.listdir(self.temp))
        self.assertEqual(self._run(), (2, 1500))
        self.assertEqual(sorted(os.listdir(self.temp)), before)

    def test_an_empty_folder_counts_nothing(self):
        self.assertEqual(self._run(), (0, 0))

    def test_an_unreadable_answer_is_none(self):
        self.assertIsNone(agent_temp.leftovers(lambda *a, **k: (False, "", "no such container"), "cid"))
        self.assertIsNone(agent_temp.leftovers(lambda *a, **k: (True, "what", ""), "cid"))


class CheckTests(unittest.TestCase):
    def setUp(self):
        self.launcher = DockerComposeLauncher()
        self.launcher.services = ["web", *PAIR]

    def check(self, found, rows=None, **kwargs):
        with patch.object(self.launcher, "_container_states", return_value=_rows(*PAIR) if rows is None else rows), \
                patch("composer.agent_temp.leftovers", return_value=found) as probe:
            result = self.launcher._check_agent_temp(**kwargs)
        self.probe = probe
        return result

    def test_warns_with_the_count_and_size(self):
        result = self.check((2249, 8_900_000_000))
        self.assertEqual((result["level"], result["name"]), (WARN, "agent-temp-files"))
        self.assertIn("2249", result["message"])
        self.assertIn("8.9 GB", result["message"])
        self.assertIn("check --fix", result["fix"])
        self.assertEqual(self.probe.call_args.args[1], "id-composer-agent")
        self.assertEqual(self.launcher._agent_temp_services, ["composer-executor", "composer-agent"])

    def test_nothing_is_reported_without_leftovers_an_answer_or_a_running_agent(self):
        self.assertIsNone(self.check((0, 0)))
        self.assertIsNone(self.check(None))
        self.assertIsNone(self.check((5, 5), rows=_rows(*PAIR, state="exited")))
        self.probe.assert_not_called()
        self.assertEqual(self.launcher._agent_temp_services, [])

    def test_after_a_repair_a_clean_agent_reads_ok(self):
        self.assertEqual(self.check((0, 0), report_ok=True)["level"], OK)

    def test_a_stopped_executor_is_not_started(self):
        self.check((3, 9), rows=_rows("composer-agent") + _rows("composer-executor", state="exited"))
        self.assertEqual(self.launcher._agent_temp_services, ["composer-agent"])


class FixTests(_FixRun):
    def test_a_confirmed_fix_recreates_the_pair(self):
        self.run_fix(self.plan(agent_temp=["composer-executor", "composer-agent"]))
        self.assertEqual(self.launcher._fix_force_recreate, set(PAIR))

    def test_the_lifecycle_step_recreates_the_pair_though_no_file_changed(self):
        model = {"name": "shop", "services": {name: {"image": "x"} for name in ["web", *PAIR]}}
        self.launcher._fix_restarted = set()
        self.launcher._fix_force_recreate = set(PAIR)
        with patch.object(self.launcher, "compose_config_json", return_value=model), \
                patch.object(self.launcher, "resolve_secrets", return_value=(True, "")), \
                patch.object(self.launcher, "_container_states", return_value=_rows("web", *PAIR)), \
                patch.object(self.launcher, "recreate_containers", return_value=(True, "", "")) as recreate, \
                patch.object(self.launcher, "_wait_healthy", return_value=(True, "")), _in(self.root):
            fixes = self.launcher._finish_fix(SimpleNamespace(no_recreate=False), self.launcher._lifecycle_baseline())
        self.assertEqual([call.args[0] for call in recreate.call_args_list], [["composer-executor", "composer-agent"]])
        self.assertEqual([(fix["name"], fix["level"]) for fix in fixes], [("fix:recreate-resident", OK)])

    def _planned(self, **kwargs):
        self.launcher._agent_temp_services = ["composer-executor", "composer-agent"]
        args = SimpleNamespace(**{"no_recreate": False, "resident_apply": False, **kwargs})
        return self.launcher._agent_temp_repair(args)

    def test_a_panel_apply_and_no_recreate_leave_the_pair_alone(self):
        self.assertEqual(self._planned(), ["composer-executor", "composer-agent"])
        self.assertEqual(self._planned(resident_apply=True), [])
        self.assertEqual(self._planned(no_recreate=True), [])

    def test_the_confirmation_names_the_pair(self):
        self.launcher.services = ["web", *PAIR]
        life = self.launcher._lifecycle_expectation(self.plan(agent_temp=["composer-executor", "composer-agent"]))
        self.assertEqual(life["resident"], ["composer-executor", "composer-agent"])
        self.assertEqual(life["recreate"], [])


if __name__ == "__main__":
    unittest.main()
