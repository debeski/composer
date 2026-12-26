import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from composer.docker_compose_manager import DockerComposeMixin
from composer.cli import parse_args
from composer.launcher import DockerComposeLauncher


class RuntimeOverrideHarness(DockerComposeMixin):
    def __init__(self):
        self.services = ["web"]
        self.composer_version = "test-version"
        self.dev_mode = False
        self.compose_runtime_override = None
        self.last_runtime_diagnostic = ""
        self.loaded_secrets = []


class RuntimeOverrideTests(unittest.TestCase):
    def test_skip_config_reaches_every_service_without_changing_project_files(self):
        import yaml

        launcher = RuntimeOverrideHarness()
        launcher.services = ["web", "celery", "composer-agent"]
        launcher.skip_config = True
        with tempfile.TemporaryDirectory() as tmpdir:
            launcher.compose_runtime_override = Path(tmpdir) / "override.yml"
            self.assertTrue(launcher.sync_runtime_compose_override())
            services = yaml.safe_load(launcher.compose_runtime_override.read_text())["services"]
            for service in launcher.services:
                self.assertEqual(services[service]["environment"]["DLUX_SKIP_CONFIG_IMPORT"], "True")

    def test_skip_config_is_opt_in_for_start_and_update(self):
        with patch("sys.argv", ["composer", "--skip-config", "-d"]):
            self.assertTrue(parse_args().skip_config)
        with patch("sys.argv", ["composer"]):
            self.assertFalse(parse_args().skip_config)
        launcher = DockerComposeLauncher()
        with patch.dict(os.environ, {}, clear=True):
            launcher.configure_update(["--skip-config"])
            self.assertTrue(launcher.skip_config)
            launcher.configure_update([])
            self.assertFalse(launcher.skip_config)

    def test_override_does_not_require_a_writable_project_directory(self):
        original_cwd = Path.cwd()
        with tempfile.TemporaryDirectory() as project_dir:
            project_path = Path(project_dir)
            project_path.chmod(0o555)
            try:
                os.chdir(project_path)
                launcher = RuntimeOverrideHarness()

                self.assertTrue(launcher.sync_runtime_compose_override())
                override = launcher.compose_runtime_override
                self.assertIsNotNone(override)
                self.assertNotEqual(override.parent.resolve(), project_path.resolve())
                self.assertEqual(list(project_path.iterdir()), [])
                self.assertEqual(
                    override.read_text(encoding="utf-8"),
                    'services:\n  web:\n    environment:\n      COMPOSER_VERSION: "test-version"\n',
                )

                launcher.remove_runtime_compose_override()
                self.assertFalse(override.exists())
            finally:
                os.chdir(original_cwd)
                project_path.chmod(0o755)

    def test_tempfile_creation_failure_becomes_a_runtime_diagnostic(self):
        launcher = RuntimeOverrideHarness()

        with patch(
            "composer.docker_compose_manager.runtime_override.tempfile.mkstemp",
            side_effect=PermissionError("temporary storage unavailable"),
        ):
            self.assertFalse(launcher.sync_runtime_compose_override())

        self.assertIsNone(launcher.compose_runtime_override)
        self.assertIn("Failed to create Composer runtime override", launcher.last_runtime_diagnostic)
        self.assertIn("temporary storage unavailable", launcher.last_runtime_diagnostic)

    def test_override_passes_loaded_secrets_only_to_resident_updater(self):
        launcher = RuntimeOverrideHarness()
        launcher.services = ["web", "composer-updater"]
        launcher.loaded_secrets = ["POSTGRES_PASSWORD", "EMPTY_OPTION"]

        with patch.dict(
            os.environ,
            {"POSTGRES_PASSWORD": "s3cret:quoted", "EMPTY_OPTION": ""},
            clear=False,
        ):
            self.assertTrue(launcher.sync_runtime_compose_override())
            contents = launcher.compose_runtime_override.read_text(encoding="utf-8")

        web, updater = contents.split("  composer-updater:", 1)
        self.assertNotIn("POSTGRES_PASSWORD", web)
        self.assertIn(
            'COMPOSER_INHERITED_SECRET_KEYS: "EMPTY_OPTION,POSTGRES_PASSWORD"',
            updater,
        )
        self.assertIn('"POSTGRES_PASSWORD": "s3cret:quoted"', updater)
        self.assertIn('"EMPTY_OPTION": ""', updater)
        self.assertEqual(launcher.compose_runtime_override.stat().st_mode & 0o777, 0o600)
        launcher.remove_runtime_compose_override()

    def _override_for(self, version, services):
        import yaml

        launcher = RuntimeOverrideHarness()
        launcher.composer_version = version
        launcher.services = services
        with tempfile.TemporaryDirectory() as tmpdir:
            launcher.compose_runtime_override = Path(tmpdir) / "override.yml"
            with patch.dict(os.environ, {}, clear=False):
                os.environ.pop("COMPOSER_WATCH_SELF_SERVICE", None)
                self.assertTrue(launcher.sync_runtime_compose_override())
            return yaml.safe_load(launcher.compose_runtime_override.read_text())["services"]

    def test_a_composer_upgrade_leaves_third_party_services_unchanged(self):
        stack = [
            "web", "worker", "smtp-relay", "db", "redis", "caddy",
            "composer-agent", "composer-executor",
        ]
        old = self._override_for("1.12.4", stack)
        new = self._override_for("1.12.7", stack)

        for service in ("smtp-relay", "db", "redis", "caddy", "composer-executor"):
            self.assertEqual(old.get(service), new.get(service), service)
            self.assertNotIn(service, new)
        for service in ("web", "worker", "composer-agent"):
            self.assertEqual(new[service]["environment"]["COMPOSER_VERSION"], "1.12.7")

    def test_the_named_resident_service_still_gets_the_version(self):
        launcher = RuntimeOverrideHarness()
        launcher.services = ["db", "my-agent"]
        with tempfile.TemporaryDirectory() as tmpdir:
            launcher.compose_runtime_override = Path(tmpdir) / "override.yml"
            with patch.dict(os.environ, {"COMPOSER_WATCH_SELF_SERVICE": "my-agent"}):
                self.assertTrue(launcher.sync_runtime_compose_override())
            self.assertEqual(
                launcher.compose_runtime_override.read_text(encoding="utf-8"),
                'services:\n  my-agent:\n    environment:\n'
                '      COMPOSER_VERSION: "test-version"\n',
            )

    def test_an_override_with_nothing_to_add_is_an_empty_mapping(self):
        import yaml

        self.assertEqual(self._override_for("1.12.7", ["db", "redis"]), {})
        launcher = RuntimeOverrideHarness()
        launcher.services = ["db"]
        with tempfile.TemporaryDirectory() as tmpdir:
            launcher.compose_runtime_override = Path(tmpdir) / "override.yml"
            self.assertTrue(launcher.sync_runtime_compose_override())
            self.assertEqual(
                yaml.safe_load(launcher.compose_runtime_override.read_text()),
                {"services": {}},
            )

    def test_dev_mode_still_reaches_every_service(self):
        import yaml

        launcher = RuntimeOverrideHarness()
        launcher.services = ["web", "db"]
        launcher.dev_mode = True
        with tempfile.TemporaryDirectory() as tmpdir:
            launcher.compose_runtime_override = Path(tmpdir) / "override.yml"
            self.assertTrue(launcher.sync_runtime_compose_override())
            services = yaml.safe_load(launcher.compose_runtime_override.read_text())["services"]
        self.assertEqual(services["db"]["environment"], {"DEBUG": "True", "DEBUG_STATUS": "True"})
        self.assertEqual(services["web"]["environment"]["COMPOSER_VERSION"], "test-version")


if __name__ == "__main__":
    unittest.main()
