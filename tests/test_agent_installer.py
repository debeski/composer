import json
import os
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from tests.compose_model import docker_ok, resolve
from composer.agent_installer import AgentInstallError, enable_agent, run_enable_agent, run_enable_executor
from composer.cli import parse_enable_agent_args, parse_enable_executor_args


COMPOSE = """name: demo_project

services:
  db:
    image: postgres:17
    networks:
      - internal
  redis:
    image: redis:7
    networks:
      - internal
  web:
    image: ${WEB_IMAGE:-registry.example/demo:latest}
    networks:
      - internal
  celery:
    image: ${WEB_IMAGE:-registry.example/demo:latest}
    networks:
      - egress
      - internal
  dlux-updater:
    image: ${WEB_IMAGE:-registry.example/demo:latest}
    networks:
      - egress
  caddy:
    image: caddy:latest
    networks:
      - frontend
  # Composer-as-updater start
  docker-socket-proxy:
    image: tecnativa/docker-socket-proxy:latest
    volumes:
      - /var/run/docker.sock:/var/run/docker.sock:ro
    networks:
      - docker_proxy

  composer-updater:
    image: debeski/composer:latest
    command:
      - watch
      - --check-image
      - ${WEB_IMAGE:-registry.example/demo:latest}
    environment:
      WEB_IMAGE: "${WEB_IMAGE:-registry.example/demo:latest}"
      COMPOSER_VERSION_LABEL: "org.example.dlux_baked_version"
    networks:
      - egress
      - docker_proxy
  # Composer-as-updater end

volumes:
  postgres_data:
  dlux_runtime:
  caddy_data:

networks:
  frontend:
    driver: bridge
  egress:
    driver: bridge
  internal:
    internal: true
  # Isolated path from composer-updater to the docker-socket-proxy only.
  docker_proxy:
    internal: true
"""


def create_project(root: Path, dlux_version="1.5.0"):
    (root / "requirements.txt").write_text(
        f"django-lux[updater]=={dlux_version}\n",
        encoding="utf-8",
    )
    (root / "compose.yml").write_text(COMPOSE, encoding="utf-8")


def create_deployment(root: Path):
    (root / "compose.yml").write_text(COMPOSE, encoding="utf-8")


class AgentInstallerTests(unittest.TestCase):
    def test_dry_run_is_read_only_and_reports_the_candidate(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            create_project(root)

            result = enable_agent(str(root), include_diff=True)

            self.assertFalse(result["applied"])
            self.assertEqual(result["files"], ["compose.yml"])
            self.assertEqual(result["warnings"], [])
            self.assertIn("--- a/compose.yml", result["diff"])
            self.assertIn("+  composer-agent:", result["diff"])
            self.assertEqual((root / "compose.yml").read_text(encoding="utf-8"), COMPOSE)
            self.assertFalse((root / ".xclude").exists())

    def test_apply_validates_before_atomic_write_and_preserves_original(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            create_project(root)
            (root / "compose.yml").chmod(0o600)
            runner = Mock(side_effect=docker_ok)

            with patch("composer.agent_installer.dev_override.shutil.which", return_value="/usr/bin/docker"):
                result = enable_agent(str(root), apply=True, command_runner=runner)

            updated = (root / "compose.yml").read_text(encoding="utf-8")
            self.assertTrue(result["applied"])
            self.assertNotIn("composer-updater:", updated)
            self.assertIn("composer-agent:", updated)
            # Straight to the hardened topology: the executor deploys, so it alone
            # carries the secrets read capability, and there is no Docker proxy.
            self.assertIn("composer-executor:", updated)
            self.assertIn("cap_drop:\n      - ALL", updated)
            self.assertIn("cap_add:\n      - DAC_OVERRIDE", updated)
            self.assertNotIn("DAC_READ_SEARCH", updated)
            self.assertNotIn("docker-socket-proxy", updated)
            self.assertIn("composer_agent_state:", updated)
            self.assertIn('COMPOSER_AGENT_RESTART_SERVICES: "web,celery,caddy"', updated)
            self.assertIn(
                'COMPOSER_EXCLUDE_SERVICES: "composer-agent,composer-executor,db,redis"',
                updated,
            )
            self.assertEqual(result["command"], "./start.sh")
            self.assertEqual((root / "compose.yml").stat().st_mode & 0o777, 0o600)
            backup = Path(result["backup_root"]) / "compose.yml"
            self.assertEqual(backup.read_text(encoding="utf-8"), COMPOSE)
            validation = runner.call_args_list[1]
            self.assertEqual(validation.args[0][-5:], ["-f", "-", "config", "--format", "json"])
            self.assertEqual(validation.kwargs["input"], updated)

            with patch("composer.agent_installer.dev_override.shutil.which", return_value="/usr/bin/docker"):
                repeated = enable_agent(str(root), apply=True, command_runner=runner)
            self.assertTrue(repeated["applied"])
            self.assertEqual(repeated["files"], [])
            self.assertEqual(repeated["backup_root"], "")
            self.assertEqual(repeated["command"], "")

    def test_legacy_networks_image_and_label_are_carried_forward(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            create_project(root)

            with patch("composer.agent_installer.dev_override.shutil.which", return_value="/usr/bin/docker"):
                enable_agent(str(root), apply=True, command_runner=Mock(side_effect=docker_ok))

            updated = (root / "compose.yml").read_text(encoding="utf-8")
            proxy, agent = updated.split("  composer-agent:\n")
            self.assertIn("    networks:\n      - docker_proxy\n", proxy)
            self.assertIn("    networks:\n      - egress\n      - docker_proxy\n", agent)
            self.assertIn('COMPOSER_VERSION_LABEL: "org.example.dlux_baked_version"', updated)
            self.assertIn('WEB_IMAGE: "${WEB_IMAGE:-registry.example/demo:latest}"', updated)
            self.assertIn("      - ${WEB_IMAGE:-registry.example/demo:latest}\n", updated)
            self.assertNotIn("dlux_update_egress", updated)
            self.assertNotIn("demo_project_docker_proxy", updated)
            self.assertNotIn("org.demo_project.dlux_baked_version", updated)

    def test_undeclared_legacy_networks_are_reported_before_any_write(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            create_project(root)
            contents = (root / "compose.yml").read_text(encoding="utf-8")
            contents = contents.replace("  docker_proxy:\n    internal: true\n", "")
            (root / "compose.yml").write_text(contents, encoding="utf-8")

            with self.assertRaisesRegex(AgentInstallError, "undeclared networks: docker_proxy"):
                enable_agent(str(root))

            self.assertEqual((root / "compose.yml").read_text(encoding="utf-8"), contents)

    def test_mixed_agent_and_legacy_topology_is_rejected(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            create_project(root)
            contents = (root / "compose.yml").read_text(encoding="utf-8")
            contents = contents.replace(
                "  # Composer-as-updater start",
                "  # DjangoLux Composer agent start\n  composer-agent:\n"
                "    image: debeski/composer:latest\n"
                "  # DjangoLux Composer agent end\n  # Composer-as-updater start",
            ).replace("  dlux_runtime:\n", "  dlux_runtime:\n  composer_agent_state:\n")
            (root / "compose.yml").write_text(contents, encoding="utf-8")

            with self.assertRaisesRegex(AgentInstallError, "both agent and legacy"):
                enable_agent(str(root))

    def test_validation_failure_leaves_project_untouched(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            create_project(root)
            runner = Mock(
                side_effect=(
                    SimpleNamespace(returncode=0, stdout="ok", stderr=""),
                    SimpleNamespace(returncode=1, stdout="", stderr="invalid compose"),
                )
            )

            with patch("composer.agent_installer.dev_override.shutil.which", return_value="/usr/bin/docker"):
                with self.assertRaisesRegex(AgentInstallError, "no project files were changed"):
                    enable_agent(str(root), apply=True, command_runner=runner)

            self.assertEqual((root / "compose.yml").read_text(encoding="utf-8"), COMPOSE)
            self.assertFalse((root / ".xclude").exists())

    @unittest.skipIf(hasattr(os, "geteuid") and os.geteuid() == 0, "root writes read-only files")
    def test_a_read_only_file_stops_apply_before_a_container_is_removed(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            create_project(root)
            (root / "compose.yml").chmod(0o444)
            runner = Mock(side_effect=docker_ok)

            with patch("composer.agent_installer.dev_override.shutil.which", return_value="/usr/bin/docker"):
                with self.assertRaisesRegex(PermissionError, "compose.yml"):
                    enable_agent(str(root), apply=True, command_runner=runner)

            self.assertEqual([call.args[0] for call in runner.call_args_list if "rm" in call.args[0]], [])
            self.assertFalse((root / ".xclude").exists())

    @unittest.skipIf(hasattr(os, "geteuid") and os.geteuid() == 0, "root writes read-only folders")
    def test_an_archive_that_cannot_be_written_stops_apply_before_a_container_is_removed(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            create_project(root)
            (root / ".xclude").mkdir()
            (root / ".xclude").chmod(0o555)
            before = (root / "compose.yml").read_text(encoding="utf-8")
            runner = Mock(side_effect=docker_ok)
            try:
                with patch("composer.agent_installer.dev_override.shutil.which", return_value="/usr/bin/docker"), \
                        self.assertRaises(OSError):
                    enable_agent(str(root), apply=True, command_runner=runner)
            finally:
                (root / ".xclude").chmod(0o755)
            self.assertEqual([call.args[0] for call in runner.call_args_list if "rm" in call.args[0]], [])
            self.assertEqual((root / "compose.yml").read_text(encoding="utf-8"), before)

    def test_a_file_that_cannot_be_written_is_a_message_and_exit_2(self):
        for run, parse, name in (
            (run_enable_agent, parse_enable_agent_args, "enable_agent"),
            (run_enable_executor, parse_enable_executor_args, "enable_executor"),
        ):
            with self.subTest(command=name), patch(
                f"composer.agent_installer.migrations.{name}", side_effect=PermissionError("compose.yml is read-only")
            ), patch("builtins.print") as output:
                self.assertEqual(run(parse(["--apply"])), 2)
                self.assertIn("compose.yml is read-only", output.call_args.args[0])
                self.assertEqual(run(parse(["--apply", "--json"])), 2)
                self.assertEqual(json.loads(output.call_args.args[0]), {"error": "compose.yml is read-only"})

    def test_apply_refuses_an_old_or_unverified_dlux_bridge(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            create_project(root, dlux_version="1.4.15")
            dry_run = enable_agent(str(root))
            self.assertIn("1.5.0", dry_run["warnings"][0])
            with self.assertRaisesRegex(AgentInstallError, "Upgrade DjangoLux first"):
                enable_agent(str(root), apply=True)

    def test_deployment_directory_without_project_sources_can_migrate(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            create_deployment(root)
            runner = Mock(side_effect=docker_ok)

            dry_run = enable_agent(str(root))
            self.assertEqual(dry_run["files"], ["compose.yml"])
            self.assertIn("No dependency manifest", dry_run["warnings"][0])

            with patch("composer.agent_installer.dev_override.shutil.which", return_value="/usr/bin/docker"):
                result = enable_agent(str(root), apply=True, command_runner=runner)

            self.assertTrue(result["applied"])
            self.assertIn("composer-agent:", (root / "compose.yml").read_text(encoding="utf-8"))

    def test_json_cli_contract_is_machine_forwardable(self):
        args = parse_enable_agent_args(["--json"])
        result = {
            "applied": False,
            "files": ["compose.yml"],
            "command": "redeploy",
            "backup_root": "",
            "warnings": [],
        }
        with patch("composer.agent_installer.migrations.enable_agent", return_value=result), patch(
            "builtins.print"
        ) as output:
            self.assertEqual(run_enable_agent(args), 0)
        self.assertEqual(json.loads(output.call_args.args[0]), result)


class RestartLabelMigrationTests(unittest.TestCase):
    def test_missing_restart_labels_are_added_without_rewriting_services(self):
        from composer.agent_installer import _ensure_restart_labels

        source = """name: demo

services:
  db:
    image: postgres:17
  web:
    image: demo:latest
    labels:
      existing: "kept"
  custom:
    image: sidecar:latest

volumes:
  data:
"""
        updated = _ensure_restart_labels(source, "demo")

        self.assertIn('      org.dlux.restart: "protected"\n    image: postgres:17', updated)
        self.assertIn('      org.dlux.restart: "safe"\n      existing: "kept"', updated)
        self.assertNotIn("custom:\n    labels:", updated)
        self.assertEqual(_ensure_restart_labels(updated, "demo"), updated)

    def test_labels_written_as_a_list_stay_a_list(self):
        from composer.agent_installer import normalize_restart_labels

        source = """name: demo
services:
  web:
    image: demo:latest
    labels:
      # for the proxy
      - "traefik.enable=true"
  worker:
    image: demo:latest
    labels:
    - own=1
  db:
    image: postgres:17
"""
        with tempfile.TemporaryDirectory() as temp_dir:
            path = Path(temp_dir) / "compose.yml"
            path.write_text(source, encoding="utf-8")
            with patch("composer.agent_installer.dev_override.shutil.which", return_value="/usr/bin/docker"):
                normalize_restart_labels(
                    temp_dir, apply=True, allow_unverified_dlux=True, command_runner=Mock(side_effect=docker_ok))
            services = resolve([path])["services"]
            self.assertEqual(normalize_restart_labels(temp_dir)["files"], [])
        self.assertEqual(services["web"]["labels"], {"org.dlux.restart": "safe", "traefik.enable": "true"})
        self.assertEqual(services["worker"]["labels"], {"org.dlux.restart": "safe", "own": "1"})
        self.assertEqual(services["db"]["labels"], {"org.dlux.restart": "protected"})


DEV_OVERRIDE_LEGACY = """name: demo

services:
  smtp-relay:
    build: .
    image: !reset null

  dlux-updater:
    build: .
    image: !reset null
    volumes: !override
      - ./:/app:rw
      - dlux_runtime:/opt/dlux-runtime:rw

  web:
    build: .
    image: !reset null
    environment:
      BASE_URL: "http://localhost:90"

  celery:
    build: .
    image: !reset null
    command: ["python", "-m", "tools.dlux_runtime_supervisor", "--", "python", "-m", "celery"]
    volumes: !override
      - dlux_runtime:/opt/dlux-runtime:ro
"""


class DevOverrideMigrationTests(unittest.TestCase):
    def test_dev_override_drops_updater_and_keeps_celery_runtime_writable(self):
        from composer.agent_installer import _transform_dev_init_override

        updated = _transform_dev_init_override(DEV_OVERRIDE_LEGACY, "demo")

        self.assertNotIn("  dlux-updater:\n", updated)
        self.assertNotIn("tools.dlux_runtime_supervisor", updated)
        self.assertIn("dlux.updater.supervisor", updated)
        self.assertIn("dlux_runtime:/opt/dlux-runtime:rw", updated)
        self.assertIn('      DLUX_INLINE_UPDATES_ENABLED: "False"', updated)
        self.assertEqual(_transform_dev_init_override(updated, "demo"), updated)

    def test_dev_override_keeps_the_worker_runtime_writable_too(self):
        from composer.agent_installer import _transform_dev_init_override

        source = DEV_OVERRIDE_LEGACY.replace(
            "  celery:\n",
            "  worker:\n    build: .\n    volumes: !override\n      - dlux_runtime:/opt/dlux-runtime:ro\n\n  celery:\n",
        )
        updated = _transform_dev_init_override(source, "demo")
        worker = updated.split("  worker:\n", 1)[1].split("\n\n", 1)[0]

        self.assertIn("dlux_runtime:/opt/dlux-runtime:rw", worker)
        self.assertIn('DLUX_INLINE_UPDATES_ENABLED: "False"', worker)

    def test_dev_override_apply_validates_the_merged_compose_candidate(self):
        from composer.agent_installer import migrate_dlux_dev_override

        base = """name: demo

services:
  web:
    image: demo:latest
  celery:
    image: demo:latest
volumes:
  dlux_runtime:
"""
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            (root / "compose.yml").write_text(base, encoding="utf-8")
            (root / "compose.dev.yml").write_text(DEV_OVERRIDE_LEGACY, encoding="utf-8")
            runner = Mock(side_effect=docker_ok)

            with patch("composer.agent_installer.dev_override.shutil.which", return_value="/usr/bin/docker"):
                result = migrate_dlux_dev_override(str(root), apply=True, command_runner=runner)

            self.assertTrue(result["applied"])
            validation = runner.call_args_list[1]
            self.assertEqual(validation.args[0][-7:], ["-f", str((root / "compose.yml").resolve()), "-f", "-", "config", "--format", "json"])
            self.assertIn('DLUX_INLINE_UPDATES_ENABLED: "False"', validation.kwargs["input"])


DLUX_UPDATER_LEGACY = '''name: demo_project

services:
  smtp-relay:
    image: ${WEB_IMAGE:-demo:latest}
    command: ["python", "-m", "tools.smtp_relay"]
    volumes:
      - ./tools/smtp_relay:/app/tools/smtp_relay:ro
  web:
    image: ${WEB_IMAGE:-demo:latest}
    command: ["python", "-m", "tools.dlux_runtime_supervisor", "--", "gunicorn"]
    volumes:
      - ./tools:/app/tools:ro
  dlux-updater:
    image: ${WEB_IMAGE:-demo:latest}
    command: ["python", "-m", "tools.dlux_runtime_supervisor", "--no-watch", "--", "bash", "-c", "python manage.py migrator && exec python manage.py dlux_update_worker"]
    volumes:
      - type: bind
        source: ./tools
        target: /app/tools
        read_only: true

volumes:
  dlux_runtime:
'''


class DluxUpdaterMigrationTests(unittest.TestCase):
    def test_parse_dlux_version(self):
        from composer.agent_installer import parse_dlux_version

        self.assertEqual(parse_dlux_version("1.6.2"), (1, 6, 2))
        self.assertEqual(parse_dlux_version("dlux 1.7\n"), (1, 7, 0))
        self.assertIsNone(parse_dlux_version("nope"))

    def test_transform_is_surgical_and_idempotent(self):
        from composer.agent_installer import _migrate_dlux_updater_command

        migrated = _migrate_dlux_updater_command(DLUX_UPDATER_LEGACY, "demo_project")
        self.assertNotIn("tools.dlux_runtime_supervisor", migrated)
        self.assertNotIn("tools.smtp_relay", migrated)
        self.assertNotIn("./tools:/app/tools:ro", migrated)
        self.assertNotIn("target: /app/tools", migrated)
        self.assertNotIn("./tools/smtp_relay:/app/tools/smtp_relay:ro", migrated)
        self.assertIn('"python", "-m", "dlux.updater.supervisor"', migrated)
        self.assertIn('"python", "-m", "dlux.smtp_relay"', migrated)
        self.assertIn("python manage.py dlux_reconcile; python manage.py migrator", migrated)
        # Idempotent — no double reconcile, no re-rename.
        self.assertEqual(_migrate_dlux_updater_command(migrated, "demo_project"), migrated)
        self.assertEqual(migrated.count("dlux_reconcile"), 1)

    def test_dropping_a_mount_keeps_the_keys_after_it(self):
        from composer.agent_installer import _migrate_dlux_updater_command

        after = """    command: ["python", "-m", "dlux.smtp_relay"]
    restart: unless-stopped
    x-note.local: kept
"""
        source = """name: demo

services:
  smtp-relay:
    image: demo:latest
    volumes:
      - ./tools:/app/tools:ro
""" + after
        self.assertEqual(
            _migrate_dlux_updater_command(source, "demo"),
            source.replace("    volumes:\n      - ./tools:/app/tools:ro\n", ""),
        )
        kept = source.replace("    volumes:\n", "    volumes:\n      - data:/data\n")
        self.assertEqual(
            _migrate_dlux_updater_command(kept, "demo"), kept.replace("      - ./tools:/app/tools:ro\n", "")
        )

    def test_dropping_a_mount_keeps_the_comments_after_it(self):
        from composer.agent_installer import _migrate_dlux_updater_command

        source = """name: demo

services:
  web:
    image: demo:latest
    command: |
      serve
    volumes:
      # the old package
      - ./tools:/app/tools:ro
    # why it restarts
    restart: always
  smtp-relay:
    image: demo:latest
    volumes:
      - ./tools:/app/tools:ro
  # DjangoLux Composer agent start
  composer-agent:
    image: composer:latest
  # DjangoLux Composer agent end
"""
        dropped = "    volumes:\n      - ./tools:/app/tools:ro\n"
        self.assertEqual(
            _migrate_dlux_updater_command(source, "demo"),
            source.replace("      # the old package\n", "").replace(dropped, ""),
        )

    def test_floor_tracks_the_highest_retired_module(self):
        from composer.agent_installer import (
            DLUX_PACKAGED_RUNTIME_MIN,
            DLUX_SMTP_RELAY_MIN,
            _runtime_migration_floor,
        )

        self.assertEqual(
            _runtime_migration_floor('command: ["python", "-m", "tools.dlux_runtime_supervisor"]'),
            DLUX_PACKAGED_RUNTIME_MIN,
        )
        self.assertEqual(_runtime_migration_floor(DLUX_UPDATER_LEGACY), DLUX_SMTP_RELAY_MIN)

    def test_migration_reports_legacy_command_as_a_change(self):
        from composer.agent_installer import migrate_dlux_updater

        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            (root / "compose.yml").write_text(DLUX_UPDATER_LEGACY, encoding="utf-8")
            self.assertEqual(migrate_dlux_updater(str(root), apply=False)["files"], ["compose.yml"])

    def test_already_current_compose_is_a_noop(self):
        from composer.agent_installer import migrate_dlux_updater, _migrate_dlux_updater_command

        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            current = _migrate_dlux_updater_command(DLUX_UPDATER_LEGACY, "demo_project")
            (root / "compose.yml").write_text(current, encoding="utf-8")
            self.assertEqual(migrate_dlux_updater(str(root), apply=False)["files"], [])


if __name__ == "__main__":
    unittest.main()
