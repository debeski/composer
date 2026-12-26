import io
import os
import sys
import unittest
from unittest.mock import patch

from composer.launcher import DockerComposeLauncher


class AgentLifecycleCommandTests(unittest.TestCase):
    def test_agent_update_targets_only_the_agent_when_no_executor(self):
        launcher = DockerComposeLauncher()
        with patch.object(launcher, "_resident_pair_scope", return_value=["composer-agent"]):
            with patch.dict(
                os.environ,
                {
                    "COMPOSER_EXCLUDE_SERVICES": "composer-agent,db",
                    "COMPOSER_ACTIVE_VERSION_FILE": "/state/active.json",
                },
                clear=True,
            ):
                launcher.configure_agent_update(
                    ["-d", "-f", "compose.alt.yml", "--status-file", "agent.json"]
                )

        self.assertEqual(launcher.pull_service, ["composer-agent"])
        self.assertEqual(launcher.up_service, ["composer-agent"])
        # The resident pair has no application service to migrate, so the hook is
        # suppressed outright rather than run with -nm (which still collects static).
        self.assertTrue(launcher.skip_post_start)
        self.assertFalse(launcher.no_migrate)
        self.assertIsNone(launcher.active_version_file)
        self.assertEqual(launcher.monitored_services, ["composer-agent"])
        self.assertEqual(launcher.exclude_services, ["db"])
        self.assertEqual(launcher.status_file, "agent.json")

    def test_agent_update_targets_the_pair_when_executor_present(self):
        launcher = DockerComposeLauncher()
        pair = ["composer-agent", "composer-executor"]
        with patch.object(launcher, "_resident_pair_scope", return_value=pair):
            with patch.dict(os.environ, {}, clear=True):
                launcher.configure_agent_update(["--status-file", "agent.json"])
        # Both resident roles are pulled + recreated from the one shared image so
        # they can never drift to different versions.
        self.assertEqual(launcher.pull_service, pair)
        self.assertEqual(launcher.up_service, pair)
        self.assertEqual(launcher.monitored_services, pair)

    def test_agent_restart_targets_only_the_agent_when_no_executor(self):
        launcher = DockerComposeLauncher()
        with patch.object(launcher, "_resident_pair_scope", return_value=["composer-agent"]):
            with patch.dict(os.environ, {"COMPOSER_EXCLUDE_SERVICES": "composer-agent"}, clear=True):
                launcher.configure_agent_restart(["-f", "compose.alt.yml"])

        self.assertIsNone(launcher.restart_service)  # uses the list form
        self.assertEqual(launcher.restart_services, ["composer-agent"])
        self.assertEqual(launcher.exclude_services, [])

    def test_agent_restart_targets_the_pair_when_executor_present(self):
        launcher = DockerComposeLauncher()
        pair = ["composer-agent", "composer-executor"]
        with patch.object(launcher, "_resident_pair_scope", return_value=pair):
            with patch.dict(os.environ, {}, clear=True):
                launcher.configure_agent_restart([])
        self.assertEqual(launcher.restart_services, pair)

    def test_agent_off_stops_the_agent_when_no_executor(self):
        launcher = DockerComposeLauncher()
        with patch.object(launcher, "_resident_pair_scope", return_value=["composer-agent"]):
            launcher.configure_agent_off([])

        with patch.object(launcher, "run_docker_compose", return_value=(True, "", "")) as run:
            launcher.down_containers()
        self.assertEqual(run.call_args.args[0], ["stop", "composer-agent"])

    def test_agent_off_stops_the_pair_when_executor_present(self):
        launcher = DockerComposeLauncher()
        pair = ["composer-agent", "composer-executor"]
        with patch.object(launcher, "_resident_pair_scope", return_value=pair):
            launcher.configure_agent_off([])

        with patch.object(launcher, "run_docker_compose", return_value=(True, "", "")) as run:
            launcher.down_containers()
        self.assertEqual(run.call_args.args[0], ["stop", "composer-agent", "composer-executor"])

    def test_resident_pair_scope_detects_executor_from_compose_services(self):
        launcher = DockerComposeLauncher()
        launcher.active_compose_files = ["compose.yml"]
        with patch.object(
            launcher, "run_docker_compose",
            return_value=(True, "web\ncomposer-agent\ncomposer-executor\ndb\n", ""),
        ):
            self.assertEqual(launcher._resident_pair_scope(), ["composer-agent", "composer-executor"])

    def test_resident_pair_scope_is_agent_only_for_legacy_stack(self):
        launcher = DockerComposeLauncher()
        launcher.active_compose_files = ["compose.yml"]
        with patch.object(
            launcher, "run_docker_compose",
            return_value=(True, "web\ncomposer-agent\ndocker-socket-proxy\n", ""),
        ):
            self.assertEqual(launcher._resident_pair_scope(), ["composer-agent"])

    def test_resident_pair_scope_falls_back_to_agent_on_discovery_failure(self):
        launcher = DockerComposeLauncher()
        launcher.active_compose_files = ["compose.yml"]
        with patch.object(launcher, "run_docker_compose", return_value=(False, "", "boom")):
            self.assertEqual(launcher._resident_pair_scope(), ["composer-agent"])

    def test_agent_lifecycle_commands_dispatch_from_nested_agent_group(self):
        methods = {
            "update": "configure_agent_update",
            "restart": "configure_agent_restart",
            "off": "configure_agent_off",
        }
        for command, method in methods.items():
            with self.subTest(command=command):
                launcher = DockerComposeLauncher()
                with (
                    patch.object(sys, "argv", ["composer", "agent", command, "-d"]),
                    patch.object(
                        launcher,
                        method,
                        side_effect=SystemExit(31),
                    ) as configure,
                    self.assertRaisesRegex(SystemExit, "31"),
                ):
                    launcher.run()

                configure.assert_called_once_with(["-d"])

    def test_agent_lifecycle_accepts_leading_global_file_flag(self):
        launcher = DockerComposeLauncher()
        with (
            patch.object(sys, "argv", ["composer", "-f", "compose.alt.yml", "agent", "update"]),
            patch.object(
                launcher,
                "configure_agent_update",
                side_effect=SystemExit(31),
            ) as configure,
            self.assertRaisesRegex(SystemExit, "31"),
        ):
            launcher.run()

        configure.assert_called_once_with(["-f", "compose.alt.yml"])

    def test_agent_lifecycle_does_not_fall_through_to_root_parser(self):
        launcher = DockerComposeLauncher()
        with (
            patch.object(sys, "argv", ["composer", "agent", "update", "-f", "compose.alt.yml"]),
            patch.object(launcher, "configure_agent_update") as configure,
            patch.object(launcher, "extract_config", side_effect=SystemExit(44)),
            patch("composer.launcher.pipeline_settings.parse_args") as root_parser,
            self.assertRaisesRegex(SystemExit, "44"),
        ):
            launcher.run()

        configure.assert_called_once_with(["-f", "compose.alt.yml"])
        root_parser.assert_not_called()


_PINNED = "debeski/composer:v1.2.9@sha256:" + "a" * 64


class UpdateSelfCommandTests(unittest.TestCase):
    def setUp(self):
        # `update self` pins the channel's signed release first (image_pin); the
        # pull and the version read below are of that pin, never the moving tag.
        from composer import image_pin

        pin = image_pin.parse_ref(_PINNED)
        resolution = image_pin.Resolution(pin=pin, current=None, changed=True)
        pinned = patch(
            "composer.image_pin.update_pin",
            return_value=(resolution, {"files": [], "command": ""}),
        )
        self.update_pin = pinned.start()
        self.addCleanup(pinned.stop)
        image = patch("composer.channel_config.resolve_self_image", return_value=_PINNED)
        image.start()
        self.addCleanup(image.stop)

    def test_update_self_pulls_and_reports_the_deployer_image(self):
        launcher = DockerComposeLauncher()
        with (
            patch.object(
                launcher, "run_command_streaming", return_value=(True, "", "")
            ) as pull,
            patch.object(
                launcher,
                "run_command",
                return_value=(True, "1.2.9\n", ""),
            ) as version,
            patch("sys.stdout", new_callable=io.StringIO),
        ):
            launcher.handle_update_self([])

        self.update_pin.assert_called_once()
        self.assertEqual(pull.call_args.args[0], ["docker", "pull", _PINNED])
        self.assertIsNotNone(pull.call_args.kwargs["progress_callback"])
        command = version.call_args.args[0]
        name = command.index("--name")
        self.assertRegex(command[name + 1], "-composer-version-[0-9a-f]{6}$")
        self.assertEqual(
            command[:name] + command[name + 6:],
            [
                "docker",
                "run",
                "--rm",
                "--entrypoint",
                "cat",
                _PINNED,
                "/app/VERSION",
            ],
        )

    def test_update_self_pin_only_writes_the_pin_and_pulls_nothing(self):
        launcher = DockerComposeLauncher()
        with (
            patch.object(launcher, "run_command_streaming") as pull,
            patch("sys.stdout", new_callable=io.StringIO) as out,
        ):
            launcher.handle_update_self(["--pin"])
        pull.assert_not_called()
        self.assertIn(f"Composer pinned to {_PINNED}", out.getvalue())

    def test_update_self_with_nothing_to_pin_pulls_nothing(self):
        # Before the first pin the deployer is the channel tag; pulling it when
        # the channel is behind moved the deployer backwards (live proof N-2).
        from composer import image_pin

        kept = image_pin.Resolution(pin=None, current=None, changed=False, note="nothing to pin.")
        self.update_pin.return_value = (kept, {"files": [], "lock_changed": False})
        launcher = DockerComposeLauncher()
        with (
            patch("composer.channel_config.resolve_self_image", return_value="debeski/composer:beta"),
            patch.object(launcher, "run_command_streaming") as pull,
            patch.object(launcher, "run_command") as version,
            patch("sys.stdout", new_callable=io.StringIO) as out,
        ):
            launcher.handle_update_self([])
        pull.assert_not_called()
        version.assert_not_called()
        self.assertIn("Nothing to update", out.getvalue())

    def test_update_self_stops_when_the_release_cannot_be_verified(self):
        from composer import image_pin

        self.update_pin.side_effect = image_pin.PinError("signature does not verify")
        launcher = DockerComposeLauncher()
        with (
            patch.object(launcher, "run_command_streaming") as pull,
            patch("sys.stdout", new_callable=io.StringIO),
            patch("sys.stderr", new_callable=io.StringIO) as errors,
            self.assertRaises(SystemExit) as exit_code,
        ):
            launcher.handle_update_self([])
        self.assertEqual(exit_code.exception.code, 1)
        self.assertIn("signature does not verify", errors.getvalue())
        pull.assert_not_called()

    def test_update_self_shows_the_pull_bar_and_stops_on_failure(self):
        launcher = DockerComposeLauncher()

        class Terminal(io.StringIO):
            def isatty(self):
                return True

        drawn = Terminal()

        def stream(cmd, **kwargs):
            for line in (
                "latest: Pulling from debeski/composer",
                "9824c27679d3: Pulling fs layer",
                "9824c27679d3: Pull complete",
            ):
                kwargs["progress_callback"](line)
            return False, "no space left on device", ""

        with (
            patch.object(launcher, "run_command_streaming", side_effect=stream),
            patch.object(launcher, "run_command") as version,
            patch("sys.stdout", new=drawn),
            patch("sys.stderr", new_callable=io.StringIO) as errors,
            self.assertRaises(SystemExit) as exit_code,
        ):
            launcher.handle_update_self([])

        self.assertEqual(exit_code.exception.code, 1)
        self.assertIn("█", drawn.getvalue())
        self.assertIn("no space left on device", errors.getvalue())
        version.assert_not_called()

    def test_self_update_dispatches_before_flat_update(self):
        launcher = DockerComposeLauncher()
        with (
            patch.object(sys, "argv", ["composer", "self", "update"]),
            patch.object(
                launcher,
                "handle_update_self",
                side_effect=SystemExit(32),
            ) as update_self,
            self.assertRaisesRegex(SystemExit, "32"),
        ):
            launcher.run()

        update_self.assert_called_once_with([])

    def test_update_self_routes_to_the_deployer_refresh(self):
        for argv, expected in (
            (["update", "self"], []),
            (["update", "-d", "self"], []),
            (["-d", "update", "self"], []),
            (["-f", "compose.prod.yml", "update", "self"], []),
            (["update", "self", "--file", "compose.prod.yml"], []),
            (["update", "--file=compose.prod.yml", "self", "--dev"], []),
            (["update", "self", "--help"], ["--help"]),
            # Wrapper 7's pin step: rejected with the usage line by 1.11.0b1 (F1).
            (["update", "self", "--pin"], ["--pin"]),
            (["update", "self", "--allow-downgrade"], ["--allow-downgrade"]),
            (["update", "self", "--allow-unverified-composer"], ["--allow-unverified-composer"]),
            (["-d", "update", "self", "--pin", "--allow-downgrade"], ["--pin", "--allow-downgrade"]),
            (["update", "--allow-unverified-composer", "self", "-f", "compose.yml", "--pin"],
             ["--allow-unverified-composer", "--pin"]),
        ):
            with self.subTest(argv=argv):
                launcher = DockerComposeLauncher()
                with (
                    patch.object(sys, "argv", ["composer", *argv]),
                    patch.object(launcher, "handle_update_self", side_effect=SystemExit(32)) as update_self,
                    patch.object(launcher, "configure_update") as configure_update,
                    self.assertRaisesRegex(SystemExit, "32"),
                ):
                    launcher.run()
                update_self.assert_called_once_with(expected)
                configure_update.assert_not_called()

    def test_update_self_takes_no_services_or_update_options(self):
        for argv in (
            ["update", "self", "web"],
            ["update", "self", "--force"],
            ["update", "self", "-a", "core"],
            ["update", "self", "self"],
            ["update", "-f", "self"],
            ["update", "self", "--pin", "web"],
            ["update", "self", "--pin", "--force"],
            ["update", "self", "--allow-downgrade", "-b"],
        ):
            with self.subTest(argv=argv):
                launcher = DockerComposeLauncher()
                with (
                    patch.object(sys, "argv", ["composer", *argv]),
                    patch("sys.stderr", new_callable=io.StringIO) as errors,
                    patch.object(launcher, "handle_update_self") as update_self,
                    self.assertRaises(SystemExit) as exit_code,
                ):
                    launcher.run()
                self.assertEqual(exit_code.exception.code, 2)
                self.assertIn("composer update self", errors.getvalue())
                update_self.assert_not_called()

    def test_every_update_self_option_is_routed_through(self):
        from composer.cli import parse_update_self_args, update_self_options

        options = update_self_options()
        for option in ("--pin", "--allow-downgrade", "--allow-unverified-composer", "-h", "--help"):
            self.assertIn(option, options)
        parsed = parse_update_self_args(["--pin", "--allow-downgrade", "--allow-unverified-composer"])
        self.assertTrue(parsed.pin and parsed.allow_downgrade and parsed.allow_unverified_composer)

    def test_self_update_alias_points_to_update_self(self):
        launcher = DockerComposeLauncher()
        with (
            patch.object(sys, "argv", ["composer", "self", "update"]),
            patch("sys.stderr", new_callable=io.StringIO) as errors,
            patch.object(launcher, "handle_update_self", side_effect=SystemExit(32)),
            self.assertRaisesRegex(SystemExit, "32"),
        ):
            launcher.run()
        self.assertIn("'self update' is deprecated; use 'composer update self'", errors.getvalue())

    def test_removed_flat_commands_fail_before_root_argparse_help(self):
        for command in ("update-self", "--update", "agent-update", "dlux-update"):
            with self.subTest(command=command):
                launcher = DockerComposeLauncher()
                with (
                    patch.object(sys, "argv", ["composer", command, "--help"]),
                    patch("sys.stderr", new_callable=io.StringIO) as errors,
                    self.assertRaises(SystemExit) as exit_code,
                ):
                    launcher.run()

                self.assertEqual(exit_code.exception.code, 2)
                self.assertIn("was removed", errors.getvalue())


if __name__ == "__main__":
    unittest.main()
