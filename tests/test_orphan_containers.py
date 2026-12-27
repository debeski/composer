"""Orphan containers: a retired service's container outlives newer files."""
import io
import json
import sys
import unittest
from contextlib import redirect_stdout
from unittest.mock import patch

from composer import orphan_containers as oc
from composer.checkup import FAIL, OK, WARN
from composer.launcher import DockerComposeLauncher

from tests.test_check_round2 import _FixRun, _in

CONFIG = {"name": "shop", "services": {"web": {}, "worker": {}, "composer-agent": {}, "composer-executor": {}}}


def _row(container, service, oneoff="False", name=None, state="running"):
    return "\t".join((container, service, oneoff, name or f"shop-{service}-1", state))


class FakeDocker:
    """Answers ``docker compose config`` and ``docker ps``; records every other call."""

    def __init__(self, rows=(), config=CONFIG, compose_ok=True, ps_ok=True, fail=()):
        self.rows = list(rows)
        self.config = config
        self.compose_ok = compose_ok
        self.ps_ok = ps_ok
        self.fail = set(fail)
        self.compose_calls = []
        self.calls = []

    def compose(self, args, timeout=None):
        self.compose_calls.append(list(args))
        if not self.compose_ok:
            return False, "", "yaml: line 3: mapping values are not allowed"
        return True, self.config if isinstance(self.config, str) else json.dumps(self.config), ""

    def command(self, argv, timeout=None, env=None):
        self.calls.append(list(argv))
        if argv[:2] == ["docker", "ps"]:
            return (True, "\n".join(self.rows) + "\n", "") if self.ps_ok else (False, "", "Cannot connect to the Docker daemon")
        if argv[1] in self.fail:
            return False, "", f"{argv[1]} refused"
        return True, "", ""


class DefinedServicesTests(unittest.TestCase):
    def test_every_profile_is_read(self):
        docker = FakeDocker()
        self.assertEqual(oc.defined_services(docker.compose),
                         ("shop", {"web", "worker", "composer-agent", "composer-executor"}))
        self.assertEqual(docker.compose_calls[0][:2], ["--profile", "*"])

    def test_unreadable_files_answer_none(self):
        self.assertIsNone(oc.defined_services(FakeDocker(compose_ok=False).compose))
        self.assertIsNone(oc.defined_services(FakeDocker(config="not json").compose))
        self.assertIsNone(oc.defined_services(FakeDocker(config={"name": "shop", "services": {}}).compose))
        self.assertIsNone(oc.defined_services(FakeDocker(config={"services": {"web": {}}}).compose))


class ListOrphansTests(unittest.TestCase):
    def test_a_retired_service_is_an_orphan(self):
        docker = FakeDocker([_row("a1", "web"), _row("c1", "celery"), _row("p1", "docker-socket-proxy", state="exited")])
        found = oc.find(docker.compose, docker.command)
        self.assertEqual(found["project"], "shop")
        self.assertEqual([entry["service"] for entry in found["orphans"]], ["celery", "docker-socket-proxy"])
        self.assertEqual(found["orphans"][1]["state"], "exited")
        ps = docker.calls[0]
        self.assertIn("label=com.docker.compose.project=shop", ps)

    def test_one_off_and_resident_containers_are_never_orphans(self):
        config = {"name": "shop", "services": {"web": {}}}
        docker = FakeDocker([
            _row("r1", "migrate", oneoff="True", name="shop-migrate-run-1"),
            _row("e1", "composer-executor"), _row("g1", "composer-agent"),
            _row("x1", "", name="unlabelled"), "garbage line",
        ], config=config)
        self.assertEqual(oc.find(docker.compose, docker.command)["orphans"], [])

    def test_docker_unavailable_answers_none(self):
        docker = FakeDocker([_row("c1", "celery")], ps_ok=False)
        self.assertIsNone(oc.find(docker.compose, docker.command))

    def test_unparsable_files_never_list_containers(self):
        docker = FakeDocker([_row("c1", "celery")], compose_ok=False)
        self.assertIsNone(oc.find(docker.compose, docker.command))
        self.assertEqual(docker.calls, [])


class RemoveTests(unittest.TestCase):
    ORPHAN = {"id": "c1", "service": "celery", "name": "shop-celery-1", "state": "running"}

    def test_stop_then_restart_off_then_remove_without_volumes(self):
        docker = FakeDocker()
        removed, failed = oc.remove(docker.command, [self.ORPHAN])
        self.assertEqual((removed, failed), (["shop-celery-1"], []))
        self.assertEqual(docker.calls, [
            ["docker", "stop", "c1"], ["docker", "update", "--restart=no", "c1"], ["docker", "rm", "c1"],
        ])
        self.assertFalse(any("-v" in call or "--volumes" in call or "-f" in call for call in docker.calls))

    def test_a_container_that_does_not_stop_is_not_removed(self):
        docker = FakeDocker(fail={"stop"})
        removed, failed = oc.remove(docker.command, [self.ORPHAN])
        self.assertEqual(removed, [])
        self.assertIn("shop-celery-1 (stop: stop refused)", failed)
        self.assertEqual(docker.calls, [["docker", "stop", "c1"]])

    def test_a_failed_remove_is_reported(self):
        removed, failed = oc.remove(FakeDocker(fail={"rm"}).command, [self.ORPHAN])
        self.assertEqual(removed, [])
        self.assertIn("rm: rm refused", failed[0])


class _Launcher(unittest.TestCase):
    def setUp(self):
        self.launcher = DockerComposeLauncher()
        self.launcher.active_compose_files = ["compose.yml"]

    def wire(self, docker):
        self.launcher.run_docker_compose = docker.compose
        self.launcher.run_command = docker.command
        return docker


class CheckTests(_Launcher):
    def test_ok_when_no_container_is_outside_the_files(self):
        self.wire(FakeDocker([_row("a1", "web")]))
        self.assertEqual(self.launcher._check_orphan_containers()["level"], OK)

    def test_no_finding_when_docker_or_the_files_cannot_be_read(self):
        self.wire(FakeDocker([_row("c1", "celery")], ps_ok=False))
        self.assertIsNone(self.launcher._check_orphan_containers())
        self.wire(FakeDocker([_row("c1", "celery")], compose_ok=False))
        self.assertIsNone(self.launcher._check_orphan_containers())
        self.assertEqual(self.launcher._orphan_containers, [])

    def test_warn_names_the_orphans_and_remembers_them_for_the_fix(self):
        self.wire(FakeDocker([_row("c1", "celery")]))
        result = self.launcher._check_orphan_containers()
        self.assertEqual(result["level"], WARN)
        self.assertEqual(result["name"], "orphan-containers")
        self.assertIn("shop-celery-1 (celery, running)", result["message"])
        self.assertIn("check --fix", result["fix"])
        self.assertIn("docker rm", result["manual"])
        self.assertEqual([entry["id"] for entry in self.launcher._orphan_containers], ["c1"])

    def test_the_runtime_override_is_left_out_of_the_read(self):
        seen = []
        docker = FakeDocker()
        self.launcher.run_docker_compose = lambda args, timeout=None: (
            seen.append(self.launcher._runtime_override_paused) or docker.compose(args, timeout)
        )
        self.launcher.run_command = docker.command
        self.launcher._check_orphan_containers()
        self.assertEqual(seen, [True])
        self.assertFalse(self.launcher._runtime_override_paused)


class FixTests(_FixRun):
    ORPHAN = {"id": "c1", "service": "celery", "name": "shop-celery-1", "state": "running"}

    def run_fix(self, plan, answer=True, listed=None):
        def confirm(title, lines, **_kwargs):
            (listed if listed is not None else []).extend(lines)
            return answer

        with patch("composer.confirmation.confirm", side_effect=confirm):
            args = __import__("types").SimpleNamespace(yes=True, file="", dev=False, no_recreate=False)
            with _in(self.root), patch.object(self.launcher, "_fix_plan", return_value=plan), \
                    patch.object(self.launcher, "_container_states", return_value=[]):
                self.launcher._capture_lifecycle = False
                return self.launcher._maybe_fix(args, [])

    def test_the_plan_lists_them_and_the_fix_removes_them(self):
        docker = FakeDocker()
        self.launcher.run_command = docker.command
        listed = []
        fixes = self.run_fix(self.plan(orphans=[self.ORPHAN]), listed=listed)
        self.assertTrue(any("shop-celery-1 (celery, running)" in line and "volumes are kept" in line
                            for line in listed), listed)
        entry = next(fix for fix in fixes if fix["name"] == "fix:orphan-containers")
        self.assertEqual(entry["level"], OK, entry)
        self.assertIn(["docker", "rm", "c1"], docker.calls)

    def test_a_declined_plan_removes_nothing(self):
        docker = FakeDocker()
        self.launcher.run_command = docker.command
        fixes = self.run_fix(self.plan(orphans=[self.ORPHAN]), answer=False)
        self.assertFalse(any(fix["name"] == "fix:orphan-containers" for fix in fixes))
        self.assertEqual(docker.calls, [])

    def test_a_failure_is_a_fail_with_the_manual_step(self):
        self.launcher.run_command = FakeDocker(fail={"stop"}).command
        entry = self.launcher._remove_orphan_containers([self.ORPHAN])
        self.assertEqual(entry["level"], FAIL)
        self.assertIn("docker update --restart=no", entry["manual"])


class UpWarningTests(_Launcher):
    def test_up_names_them_and_removes_nothing(self):
        docker = self.wire(FakeDocker([_row("a1", "web"), _row("c1", "celery")]))
        out = io.StringIO()
        with redirect_stdout(out), patch.object(self.launcher, "append_console") as console:
            names = self.launcher.warn_orphan_containers()
        self.assertEqual(names, ["shop-celery-1"])
        self.assertIn("shop-celery-1 (celery, running)", out.getvalue())
        self.assertIn("check --fix", out.getvalue())
        console.assert_called_once()
        self.assertEqual([call[:2] for call in docker.calls], [["docker", "ps"]])

    def test_up_is_silent_when_there_are_none_or_docker_cannot_say(self):
        for docker in (FakeDocker([_row("a1", "web")]), FakeDocker(ps_ok=False), FakeDocker(compose_ok=False)):
            self.wire(docker)
            out = io.StringIO()
            with redirect_stdout(out):
                self.assertEqual(self.launcher.warn_orphan_containers(), [])
            self.assertEqual(out.getvalue(), "")


class DownTests(_Launcher):
    """`--down` also removes the orphans `docker compose down` leaves behind (E28 follow-up)."""

    ROWS = [
        _row("a1", "web"), _row("c1", "celery"),
        _row("r1", "migrate", oneoff="True", name="shop-migrate-run-1"),
        _row("e1", "composer-executor"), _row("g1", "composer-agent"),
    ]

    def test_removes_orphans_only_keeping_volumes_and_names_them(self):
        config = {"name": "shop", "services": {"web": {}}}
        docker = self.wire(FakeDocker(self.ROWS, config=config))
        out = io.StringIO()
        with redirect_stdout(out), patch.object(self.launcher, "append_console") as console:
            removed = self.launcher.remove_orphan_containers_on_down()
        self.assertEqual(removed, ["shop-celery-1"])
        self.assertEqual(docker.calls[1:], [
            ["docker", "stop", "c1"], ["docker", "update", "--restart=no", "c1"], ["docker", "rm", "c1"],
        ])
        self.assertIn("shop-celery-1", out.getvalue())
        self.assertIn("volumes kept", out.getvalue())
        console.assert_called_once()

    def test_nothing_is_removed_when_none_or_unreadable(self):
        for docker in (FakeDocker([_row("a1", "web")]), FakeDocker(self.ROWS, ps_ok=False),
                       FakeDocker(self.ROWS, compose_ok=False)):
            self.wire(docker)
            out = io.StringIO()
            with redirect_stdout(out):
                self.assertEqual(self.launcher.remove_orphan_containers_on_down(), [])
            self.assertEqual(out.getvalue(), "")
            self.assertFalse([call for call in docker.calls if call[:2] != ["docker", "ps"]])

    def test_a_failure_is_warned_and_does_not_fail_the_down(self):
        self.wire(FakeDocker([_row("c1", "celery")], fail={"stop"}))
        out = io.StringIO()
        with redirect_stdout(out):
            self.assertEqual(self.launcher.remove_orphan_containers_on_down(), [])
        self.assertIn("Could not remove", out.getvalue())
        self.assertIn("shop-celery-1 (stop: stop refused)", out.getvalue())

    def _run(self, argv):
        launcher = DockerComposeLauncher()
        docker = FakeDocker([_row("c1", "celery")])
        launcher.run_docker_compose = docker.compose
        launcher.run_command = docker.command
        out = io.StringIO()
        with (
            patch.object(sys, "argv", ["composer", *argv]),
            patch.object(launcher, "extract_config"),
            patch.object(launcher, "discover_services", return_value=True),
            patch.object(launcher, "take_project_lock"),
            patch.object(launcher, "prune_build_cache", return_value=(True, "")),
            patch.object(launcher, "down_containers", return_value=(True, "")) as down,
            redirect_stdout(out),
        ):
            launcher.run()
        down.assert_called_once()
        return docker, out.getvalue()

    def test_they_go_first_or_the_network_they_use_stays(self):
        # 1.14.0b1's acceptance: a purge left the project's network, held by such a container.
        launcher, order = DockerComposeLauncher(), []
        launcher.configure_stop([])
        with (
            patch.object(launcher, "confirm_stop", return_value=True),
            patch.object(launcher, "remove_orphan_containers_on_down", side_effect=lambda: order.append("leftovers")),
            patch.object(launcher, "down_containers", side_effect=lambda: order.append("down") or (True, "")),
            redirect_stdout(io.StringIO()),
        ):
            launcher._stop()
        self.assertEqual(order, ["leftovers", "down"])

    def test_flat_down_and_stop_remove_them_with_compose_down(self):
        for argv in (["--down"], ["stop"], ["down", "-v", "-y"]):
            with self.subTest(argv=argv):
                docker, out = self._run(argv)
                self.assertIn(["docker", "rm", "c1"], docker.calls)
                self.assertFalse(any("-v" in call for call in docker.calls))
                self.assertIn("shop-celery-1", out)

    def test_a_scoped_stop_leaves_them(self):
        docker, out = self._run(["stop", "web"])
        self.assertEqual(docker.calls, [])
        self.assertNotIn("shop-celery-1", out)

    def test_plain_down_does_not_pass_compose_remove_orphans(self):
        launcher = DockerComposeLauncher()
        launcher.configure_stop([])
        with patch.object(launcher, "run_docker_compose", return_value=(True, "", "")) as run:
            launcher.down_containers()
        self.assertEqual(run.call_args.args[0], ["down"])


if __name__ == "__main__":
    unittest.main()
