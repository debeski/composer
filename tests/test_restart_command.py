import os
import sys
import unittest
from unittest.mock import patch

from composer.cli import parse_restart_args
from composer.launcher import DockerComposeLauncher


class RestartCommandTests(unittest.TestCase):
    def test_parser_accepts_restart_options_and_optional_service(self):
        args = parse_restart_args(
            ["-d", "-f", "compose.alt.yml", "--status-file", "restart.json", "web"]
        )

        self.assertTrue(args.dev)
        self.assertEqual(args.file, "compose.alt.yml")
        self.assertEqual(args.status_file, "restart.json")
        self.assertEqual(args.service, ["web"])

    def test_restart_configuration_uses_command_arguments(self):
        launcher = DockerComposeLauncher()
        with patch.dict(os.environ, {}, clear=True):
            launcher.configure_restart(
                ["-d", "-f", "compose.alt.yml", "--status-file", "restart.json", "web"]
            )

        self.assertTrue(launcher.restart_mode)
        self.assertEqual(launcher.restart_service, "web")
        self.assertEqual(launcher.active_compose_files, ["compose.alt.yml"])
        self.assertTrue(launcher.dev_mode)
        self.assertEqual(launcher.status_file, "restart.json")

    def test_unscoped_restart_uses_internal_safe_service_list(self):
        launcher = DockerComposeLauncher()
        with patch.dict(
            os.environ,
            {"COMPOSER_RESTART_SERVICES": "web,celery"},
            clear=True,
        ):
            launcher.configure_restart([])
        self.assertEqual(launcher.restart_services, ["web", "celery"])

        with patch.object(
            launcher,
            "run_docker_compose_streaming",
            return_value=(True, "", ""),
        ) as run:
            launcher.restart_containers()
        self.assertEqual(run.call_args.args[0], ["restart", "web", "celery"])

    def test_unscoped_restart_filters_explicit_exclusions_from_safe_list(self):
        launcher = DockerComposeLauncher()
        with patch.dict(
            os.environ,
            {
                "COMPOSER_RESTART_SERVICES": "web,db,celery",
                "COMPOSER_EXCLUDE_SERVICES": "db",
            },
            clear=True,
        ):
            launcher.configure_restart([])

        self.assertEqual(launcher.restart_services, ["web", "celery"])

    def test_restart_and_short_alias_are_dispatched_before_flat_arguments(self):
        for command in ("restart", "-r", "--restart"):
            with self.subTest(command=command):
                launcher = DockerComposeLauncher()
                with (
                    patch.object(sys, "argv", ["composer", command, "web"]),
                    patch.object(
                        launcher,
                        "configure_restart",
                        side_effect=SystemExit(23),
                    ) as configure_restart,
                    self.assertRaisesRegex(SystemExit, "23"),
                ):
                    launcher.run()

                configure_restart.assert_called_once_with(["web"])

    def _restart(self, readable):
        """Run `restart web` where Compose reads the files only once ``readable`` says so."""
        launcher = DockerComposeLauncher()
        secrets = []

        def compose(args, timeout=None):
            if args[:1] != ["config"]:
                return True, "", ""
            launcher.lists_read += "--services" in args
            if not readable(bool(secrets)):
                return False, "", "required variable MUST is missing a value"
            return True, "web\nworker\n" if "--services" in args else "{}", ""

        launcher.run_docker_compose, launcher.lists_read = compose, 0
        launcher.take_project_lock = launcher.extract_config = lambda: None
        launcher.render = lambda *args: launcher.rendered.append(args)
        launcher.rendered, launcher.restarted, watched = [], [], []
        launcher.resolve_secrets = lambda: (bool(secrets.append(1)) or True, "")
        launcher.restart_containers = lambda: (launcher.restarted.append(1) or True, "", "")
        launcher.monitor_health = lambda: (watched.extend(launcher.services) or True, "")
        with patch.object(sys, "argv", ["composer", "restart", "web"]):
            try:
                launcher.run()
            except SystemExit as exc:
                return launcher, watched, exc.code
        return launcher, watched, 0

    def test_restart_watches_health_when_only_the_secrets_make_the_files_readable(self):
        _launcher, watched, code = self._restart(lambda secrets_loaded: secrets_loaded)
        self.assertEqual((watched, code), (["web", "worker"], 0))

    def test_services_known_from_the_start_keep_their_states_on_the_screen(self):
        launcher, watched, code = self._restart(lambda secrets_loaded: True)
        self.assertEqual((watched, code), (["web", "worker"], 0))
        self.assertEqual(launcher.lists_read, 1, "reading the list again forgets every state")

    def test_a_named_service_restarts_also_when_every_service_is_excluded(self):
        with patch.dict(os.environ, {"COMPOSER_EXCLUDE_SERVICES": "web,worker"}):
            launcher, _watched, code = self._restart(lambda secrets_loaded: True)
        self.assertEqual((launcher.restarted, code), ([1], 0))

    def test_restart_stops_when_the_services_cannot_be_read(self):
        launcher, _watched, code = self._restart(lambda secrets_loaded: False)
        self.assertEqual((launcher.restarted, code), ([], 1))
        self.assertIn("MUST is missing", str(launcher.rendered[-1]))


if __name__ == "__main__":
    unittest.main()
