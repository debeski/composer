import contextlib
import io
import json
import os
import sys
import tempfile
import unittest
from types import SimpleNamespace
from pathlib import Path
from unittest.mock import ANY, patch

from composer.checkup import FAIL, OK, WARN
from composer.cli import parse_check_args
from composer.launcher import DockerComposeLauncher
from composer.stack_cleanup import StackCleanupError


def _args(**over):
    base = dict(
        file=None,
        dev=False,
        fix=False,
        yes=False,
        deep=False,
        deep_service="web",
        deep_command="python manage.py dlux_doctor",
        json=False,
    )
    base.update(over)
    return SimpleNamespace(**base)


class CheckArgTests(unittest.TestCase):
    def test_defaults(self):
        args = parse_check_args([])
        self.assertFalse(args.fix)
        self.assertFalse(args.deep)
        self.assertEqual(args.deep_service, "web")
        self.assertEqual(args.deep_command, "python manage.py dlux_doctor")


class ReportTests(unittest.TestCase):
    def test_the_closing_line_names_a_repair_that_failed(self):
        fine = {"level": OK, "name": "redis-persistence", "message": "fine"}
        failed = {"level": FAIL, "name": "fix:redis-persistence", "message": "The candidate was refused."}
        declined = {"level": WARN, "name": "fix:composer-pin", "message": "declined"}
        done = {"level": OK, "name": "fix:wrappers", "message": "done"}
        for fixes, code, last in (([done], 0, "✔ All checks passed."),
                                  ([done, declined], 0, "✔ All checks passed."),
                                  ([failed, declined], 1, "✖ 0 problem(s), 0 warning(s). 1 repair(s) failed.")):
            launcher = DockerComposeLauncher()
            with self.subTest(code=code, fixes=len(fixes)), patch.object(launcher, "collect_checkup", return_value=([fine], fixes)), \
                    contextlib.redirect_stdout(io.StringIO()) as out:
                self.assertEqual(launcher.run_checkup(_args(beta=False, stable=False)), code)
                self.assertEqual(out.getvalue().splitlines()[-1], last)


class DluxRuntimeVersionProbeTests(unittest.TestCase):
    """`check` created a never-started stack's volumes and bind folders.

    The probe ran `compose run --no-deps <service>`, which gives the throwaway
    container the service's mounts.
    """

    CONFIG = {
        "name": "shop",
        "services": {
            "web": {"image": "registry.example/shop:2.0", "volumes": [{"type": "volume", "source": "static"}]},
            "worker": {"build": {"context": "."}},
        },
    }

    def setUp(self):
        self.launcher = DockerComposeLauncher()
        self.launcher.active_compose_files = ["compose.yml"]
        self.launcher.services = ["web", "worker"]

    def _probe(self, service, ok=True, out="dlux 1.17.0b2\n"):
        calls = []

        def run_command(argv, **kwargs):
            calls.append(argv)
            return ok, out, ""

        with patch.object(self.launcher, "compose_config_json", return_value=self.CONFIG), \
             patch.object(self.launcher, "run_command", side_effect=run_command), \
             patch.object(self.launcher, "run_docker_compose", side_effect=AssertionError("compose run mounts the service's data")):
            version = self.launcher._dlux_runtime_version(service)
        return version, calls

    def test_the_image_is_read_in_a_container_that_mounts_nothing(self):
        version, calls = self._probe("web")
        self.assertEqual(version, (1, 17, 0))
        argv = calls[0]
        self.assertEqual(argv[:3], ["docker", "run", "--rm"])
        self.assertNotIn("-v", argv)
        self.assertNotIn("--mount", argv)
        self.assertNotIn("--volumes-from", argv)
        self.assertEqual(argv[argv.index("--network") + 1], "none")
        self.assertEqual(argv[argv.index("--pull") + 1], "missing")
        self.assertIn("registry.example/shop:2.0", argv)

    def test_a_build_only_service_is_never_built_or_pulled(self):
        version, calls = self._probe("worker", ok=False, out="")
        self.assertIsNone(version)
        argv = calls[0]
        self.assertEqual(argv[argv.index("--pull") + 1], "never")
        self.assertIn("shop-worker", argv)

    def test_an_unknown_service_is_not_probed(self):
        version, calls = self._probe("nope")
        self.assertIsNone(version)
        self.assertEqual(calls, [])


class CheckupCheckTests(unittest.TestCase):
    def setUp(self):
        self.launcher = DockerComposeLauncher()
        self.launcher.active_compose_files = ["compose.yml"]

    def test_secrets_missing_file_is_a_warning(self):
        with patch.object(self.launcher, "plaintext_env_candidates", return_value=[]):
            result = self.launcher._check_secrets()
        self.assertEqual(result["level"], WARN)

    def test_secrets_empty_file_fails(self):
        with (
            patch.object(self.launcher, "plaintext_env_candidates", return_value=["/x/.env"]),
            patch.object(self.launcher, "parse_env_file", return_value={}),
        ):
            result = self.launcher._check_secrets()
        self.assertEqual(result["level"], FAIL)

    def test_secrets_unreadable_file_fails(self):
        with (
            patch.object(self.launcher, "plaintext_env_candidates", return_value=["/x/.env"]),
            patch.object(self.launcher, "parse_env_file", side_effect=OSError("denied")),
        ):
            result = self.launcher._check_secrets()
        self.assertEqual(result["level"], FAIL)

    def test_missing_required_vars_fail_and_list_names(self):
        self.launcher.services = ["web"]
        with (
            patch.object(self.launcher, "required_compose_vars", return_value={"SECRET_KEY", "DB_PASSWORD"}),
            patch.object(self.launcher, "plaintext_env_candidates", return_value=[]),
            patch.object(self.launcher, "inherited_secret_keys", return_value=[]),
            patch.dict(os.environ, {}, clear=True),
        ):
            result = self.launcher._check_required_vars()
        self.assertEqual(result["level"], FAIL)
        self.assertIn("DB_PASSWORD", result["message"])
        self.assertIn("SECRET_KEY", result["message"])

    def test_terminal_check_detects_a_resident_only_permission_failure(self):
        self.launcher.services = ['composer-executor']
        with (
            patch.object(self.launcher, 'plaintext_env_candidates', return_value=[Path('.secrets/.env')]),
            patch.object(self.launcher, 'parse_env_file', return_value={'PASSWORD': 'never-display-this'}),
            patch.object(self.launcher, 'run_docker_compose', return_value=(True, '{"readable":false,"host_uid":231072}', '')),
        ):
            result = self.launcher._check_secrets()
        self.assertEqual(result['level'], FAIL)
        self.assertIn('launcher can read', result['message'])
        self.assertIn('231072', result['fix'])
        self.assertIn('sudo setfacl', result['fix'])
        self.assertNotIn('never-display-this', str(result))
        self.assertNotIn('composer-updater', result['fix'])

    def test_terminal_check_does_not_claim_resident_access_when_probe_unavailable(self):
        self.launcher.services = ['composer-executor']
        with patch.object(self.launcher, 'run_docker_compose', return_value=(False, '', 'not running')):
            result = self.launcher._check_executor_secret_access(Path('.secrets/.env'))
        self.assertEqual(result['level'], WARN)

    def test_a_never_started_stack_does_not_warn_about_executor_access(self):
        self.launcher.services = ['composer-executor']
        for ps in ('', '{"Service":"composer-executor","Name":"x","State":"created"}'):
            def compose(args, timeout=None, ps=ps):
                if args[0] == 'exec':
                    return False, '', 'service "composer-executor" is not running'
                return True, ps, ''
            with patch.object(self.launcher, 'run_docker_compose', side_effect=compose):
                result = self.launcher._check_executor_secret_access(Path('.secrets/.env'))
            self.assertEqual(result['level'], OK, ps)
            self.assertIn('has not started yet', result['message'])

    def test_a_started_stack_still_warns_when_the_executor_is_down(self):
        self.launcher.services = ['composer-executor']
        ps = '{"Service":"web","Name":"w","State":"running"}\n{"Service":"composer-executor","Name":"x","State":"exited"}'

        def compose(args, timeout=None):
            if args[0] == 'exec':
                return False, '', 'not running'
            return True, ps, ''
        with patch.object(self.launcher, 'run_docker_compose', side_effect=compose):
            result = self.launcher._check_executor_secret_access(Path('.secrets/.env'))
        self.assertEqual(result['level'], WARN)

    def test_resident_check_uses_its_own_access_without_docker_exec(self):
        self.launcher.resident_check = True
        self.launcher.services = ['composer-executor']
        with (
            patch.object(self.launcher, 'plaintext_env_candidates', return_value=[Path('.secrets/.env')]),
            patch.object(self.launcher, 'parse_env_file', side_effect=PermissionError('denied')),
            patch.object(self.launcher, 'mapped_host_uid', return_value=231072),
            patch.object(self.launcher, 'run_docker_compose', side_effect=AssertionError('must not exec')),
        ):
            result = self.launcher._check_secrets()
        self.assertEqual(result['level'], FAIL)
        self.assertIn('231072', result['fix'])

    def test_required_vars_satisfied_by_env_and_secrets(self):
        with (
            patch.object(self.launcher, "required_compose_vars", return_value={"SECRET_KEY", "DB_PASSWORD"}),
            patch.object(self.launcher, "plaintext_env_candidates", return_value=["/x/.env"]),
            patch.object(self.launcher, "parse_env_file", return_value={"DB_PASSWORD": "x"}),
            patch.object(self.launcher, "inherited_secret_keys", return_value=[]),
            patch.dict(os.environ, {"SECRET_KEY": "y"}, clear=True),
        ):
            result = self.launcher._check_required_vars()
        self.assertEqual(result["level"], OK)

    def test_variables_composer_sets_itself_are_not_missing(self):
        def level(dev, *names, compose_file=None):
            self.launcher.dev_mode = dev
            self.launcher.compose_file = compose_file
            with (
                patch.object(self.launcher, "required_compose_vars", return_value=set(names)),
                patch.object(self.launcher, "plaintext_env_candidates", return_value=[]),
                patch.object(self.launcher, "inherited_secret_keys", return_value=[]),
                patch.dict(os.environ, {}, clear=True),
            ):
                return self.launcher._check_required_vars()["level"]

        self.assertEqual(level(False, "COMPOSER_VERSION"), OK)
        self.assertEqual(level(True, "COMPOSER_VERSION", "DEBUG", "DEBUG_STATUS", "NGINX_PORT"), OK)
        self.assertEqual(level(False, "DEBUG"), FAIL)
        self.assertEqual(level(True, "SECRET_KEY"), FAIL)
        # build_compose_env gives the dev port only to the project's own files.
        self.assertEqual(level(True, "NGINX_PORT", compose_file="one.yml"), FAIL)
        self.assertEqual(level(True, "COMPOSER_VERSION", "DEBUG", "DEBUG_STATUS", compose_file="one.yml"), OK)

    def test_topology_legacy_is_a_fixable_warning(self):
        self.launcher.services = ["web", "composer-updater", "docker-socket-proxy"]
        result = self.launcher._check_topology()
        self.assertEqual(result["level"], WARN)
        self.assertIn("agent enable", result["fix"])

    def test_topology_agent_without_proxy_warns(self):
        self.launcher.services = ["web", "composer-agent"]
        result = self.launcher._check_topology()
        self.assertEqual(result["level"], WARN)

    def test_topology_agent_without_executor_warns_to_harden(self):
        # A functional but un-hardened agent stack: WARN (non-blocking, never
        # FAILs), surfacing the hint and committing to check --fix / executor enable.
        self.launcher.services = ["web", "composer-agent", "docker-socket-proxy"]
        result = self.launcher._check_topology()
        self.assertEqual(result["level"], WARN)
        self.assertIn("composer-executor", result["fix"])
        self.assertIn("check --fix", result["fix"])
        self.assertIn("executor enable", result["fix"])
        self.assertIn("executor-hardening", result["fix"])

    def test_topology_hardened_pair_is_ok_and_labeled(self):
        self.launcher.services = ["web", "composer-agent", "composer-executor", "docker-socket-proxy"]
        result = self.launcher._check_topology()
        self.assertEqual(result["level"], OK)
        self.assertIn("Hardened", result["message"])
        self.assertIn("composer-executor holds Docker authority", result["message"])
        self.assertNotIn("fix", result.get("fix", ""))  # nothing to nudge

    def test_topology_hardened_without_proxy_is_ok(self):
        self.launcher.services = ["web", "composer-agent", "composer-executor"]
        result = self.launcher._check_topology()
        self.assertEqual(result["level"], OK)
        self.assertIn("Hardened", result["message"])

    def test_topology_executor_without_agent_is_incomplete(self):
        self.launcher.services = ["web", "composer-executor", "docker-socket-proxy"]
        result = self.launcher._check_topology()
        self.assertEqual(result["level"], WARN)
        self.assertIn("incomplete", result["message"])

    def test_mixed_agent_and_legacy_topology_is_blocking(self):
        self.launcher.services = [
            "web",
            "composer-agent",
            "composer-updater",
            "docker-socket-proxy",
        ]
        result = self.launcher._check_topology()
        self.assertEqual(result["level"], FAIL)
        self.assertIn("Conflicting", result["message"])

    def test_removed_services_are_a_fixable_warning(self):
        self.launcher.services = ["web", "pgadmin", "db-backup", "db_backup"]
        result = self.launcher._check_removed_services()
        self.assertEqual(result["level"], WARN)
        self.assertIn("db-backup", result["message"])
        self.assertIn("db_backup", result["message"])
        self.assertIn("pgadmin", result["message"])
        self.assertIn("check --fix", result["fix"])

    def test_stack_without_removed_services_is_ok(self):
        self.launcher.services = ["web", "db", "composer-agent"]
        self.assertEqual(self.launcher._check_removed_services()["level"], OK)

    def test_legacy_proxy_routes_are_a_fixable_warning(self):
        with patch(
            "composer.proxy_cleanup.inspect_legacy_proxy_routes",
            return_value={
                "recognized": [".proxy/Caddyfile"],
                "unsupported": [],
            },
        ):
            result = self.launcher._check_proxy_routes()
        self.assertEqual(result["level"], WARN)
        self.assertIn(".proxy/Caddyfile", result["message"])

    def test_version_drift_between_deployer_and_resident_warns(self):
        self.launcher.services = ["composer-agent"]
        self.launcher.composer_version = "1.2.5"
        with patch.object(self.launcher, "run_docker_compose", return_value=(True, "1.2.3\n", "")):
            result = self.launcher._check_versions()
        self.assertEqual(result["level"], WARN)
        self.assertIn("1.2.3", result["message"])

    def test_version_resident_unavailable_is_ok(self):
        self.launcher.services = ["composer-agent"]
        with patch.object(self.launcher, "run_docker_compose", return_value=(False, "", "no container")):
            result = self.launcher._check_versions()
        self.assertEqual(result["level"], OK)


class DluxUpdaterExecutorCheckTests(unittest.TestCase):
    """Is the stack ready for DjangoLux to hand its updates to Composer?

    The `dlux-updater` SERVICE is never proposed for removal. It also runs
    `dlux_reconcile` and `migrator`, `web` gates its start on its health, and it
    is the queue worker that writes the hand-off. What 1.9.0 deletes is the
    executor code inside it.
    """

    def setUp(self):
        self.launcher = DockerComposeLauncher()
        self.launcher.active_compose_files = ["compose.yml"]

    def _check(self, services, runtime, mounted=True):
        self.launcher.services = services
        with patch.object(self.launcher, "_dlux_runtime_version", return_value=runtime), \
             patch.object(self.launcher, "_mounts_dlux_runtime", return_value=mounted):
            return self.launcher._check_dlux_updater_executor()

    def test_ok_when_the_service_is_absent(self):
        result = self._check(["web", "celery"], (1, 8, 0))
        self.assertEqual(result["level"], OK)

    def test_a_ready_stack_is_ok_and_never_proposes_removing_the_service(self):
        result = self._check(["web", "dlux-updater", "composer-executor"], (1, 8, 0))

        self.assertEqual(result["level"], OK)
        self.assertIn("composer-executor", result["message"])
        self.assertNotIn("fix", result)

    def test_no_composer_loop_means_a_request_would_never_be_executed(self):
        """Composer is required for DjangoLux updates, not an optional companion."""
        result = self._check(["web", "dlux-updater"], (1, 8, 0))

        self.assertEqual(result["level"], FAIL)
        self.assertIn("never be executed", result["message"])
        self.assertIn("--fix", result["fix"])

    def test_a_loop_without_the_runtime_volume_fails(self):
        """It cannot read the request or publish availability — silently."""
        result = self._check(
            ["web", "dlux-updater", "composer-agent"], (1, 8, 0), mounted=False)

        self.assertEqual(result["level"], FAIL)
        self.assertIn("dlux_runtime", result["message"])

    def test_an_older_runtime_is_ok_and_told_nothing_needs_changing(self):
        """Running --fix before the 1.8.0 upgrade must be a no-op, not a warning."""
        result = self._check(["web", "dlux-updater", "composer-executor"], (1, 7, 1))

        self.assertEqual(result["level"], OK)
        self.assertIn("Nothing to change now", result["message"])

    def test_warns_when_the_runtime_cannot_be_determined(self):
        result = self._check(["web", "dlux-updater"], None)

        self.assertEqual(result["level"], WARN)
        self.assertIn("could not be read", result["message"])

    def test_the_executor_is_preferred_over_the_agent_as_the_loop(self):
        self.launcher.services = ["dlux-updater", "composer-agent", "composer-executor"]
        self.assertEqual(self.launcher._package_loop_service(), "composer-executor")


class InitContainerFixGatingTests(unittest.TestCase):
    """When --fix may retire dlux-updater, and when it must refuse.

    Applying this on a host whose Compose ignores `pre_start` would remove the
    service that runs migrations and replace it with steps that never execute —
    the stack would boot unmigrated. Applying it on an image whose DjangoLux
    still performs its own updates would remove its only update path.
    """

    def _fixes(self, *, services, compose="5.3.1", dlux=(1, 8, 0), migration_files=("compose.yml",)):
        launcher = DockerComposeLauncher()
        launcher.services = list(services)
        launcher.active_compose_files = ["compose.yml"]
        args = _args(fix=True, yes=True)
        with (
            patch.object(launcher, "run_command", return_value=(True, compose, "")),
            patch.object(launcher, "_dlux_runtime_version", return_value=dlux),
            patch("composer.agent_installer.migrate_dlux_init_containers",
                  return_value={"files": list(migration_files), "command": "docker compose up -d"}),
            patch.object(launcher, "build_compose_env", return_value={}),
            patch.object(launcher, "plaintext_env_candidates", return_value=[]),
            patch("composer.wrappers.inspect_wrappers", return_value=[]),
            patch("composer.proxy_cleanup.inspect_legacy_proxy_routes",
                  return_value={"recognized": [], "unsupported": []}),
            patch("composer.agent_installer.enable_post_start_label", return_value={"files": []}),
            patch("composer.agent_installer.migrate_dlux_updater", return_value={"files": []}),
            patch("composer.agent_installer.enable_executor", return_value={"files": []}),
            patch("sys.stdout", new_callable=io.StringIO),
        ):
            return launcher._maybe_fix(args, [])

    def _names(self, fixes):
        return {entry["name"] for entry in fixes}

    def test_a_ready_stack_is_migrated(self):
        fixes = self._fixes(services=["web", "celery", "dlux-updater", "composer-agent",
                                      "composer-executor"])
        self.assertIn("fix:dlux-init-containers", self._names(fixes))
        retired = [f for f in fixes if f["name"] == "fix:dlux-init-containers"]
        self.assertIn("init containers on celery", retired[0]["message"])

    def test_a_stack_with_worker_gets_them_on_worker(self):
        """Stack schema 5: worker carries the init containers, celery is project-only."""
        fixes = self._fixes(services=["web", "worker", "celery", "dlux-updater", "composer-agent",
                                      "composer-executor"])
        retired = [f for f in fixes if f["name"] == "fix:dlux-init-containers"]
        self.assertIn("init containers on worker", retired[0]["message"])

    def test_an_old_compose_plugin_blocks_it(self):
        """It would ignore pre_start and boot the stack unmigrated."""
        fixes = self._fixes(
            services=["web", "celery", "dlux-updater", "composer-agent", "composer-executor"],
            compose="2.29.7")

        self.assertNotIn("fix:dlux-init-containers", self._names(fixes))
        blocked = [f for f in fixes if f["name"] == "dlux-init-containers"]
        self.assertTrue(blocked)
        self.assertIn("unmigrated", blocked[0]["message"])

    def test_an_older_dlux_image_blocks_it(self):
        """That service is still the deployment's only update path."""
        fixes = self._fixes(
            services=["web", "celery", "dlux-updater", "composer-agent", "composer-executor"],
            dlux=(1, 7, 1))

        self.assertNotIn("fix:dlux-init-containers", self._names(fixes))
        blocked = [f for f in fixes if f["name"] == "dlux-init-containers"]
        self.assertIn("still owns the update path", blocked[0]["message"])

    def test_an_unreadable_dlux_version_blocks_it(self):
        fixes = self._fixes(
            services=["web", "celery", "dlux-updater", "composer-agent", "composer-executor"],
            dlux=None)

        self.assertNotIn("fix:dlux-init-containers", self._names(fixes))

    def test_a_stack_without_the_service_is_left_alone(self):
        fixes = self._fixes(services=["web", "celery", "composer-agent", "composer-executor"])

        self.assertNotIn("fix:dlux-init-containers", self._names(fixes))
        self.assertNotIn("dlux-init-containers", self._names(fixes))

    def test_an_already_migrated_stack_reports_no_change(self):
        """The transform is a no-op, so it must not be offered."""
        fixes = self._fixes(
            services=["web", "celery", "dlux-updater", "composer-agent", "composer-executor"],
            migration_files=())

        self.assertNotIn("fix:dlux-init-containers", self._names(fixes))


class ComposeVersionFloorTests(unittest.TestCase):
    """Init containers landed in Compose 5.3.0.

    An older plugin ignores the `pre_start` key rather than rejecting it, so the
    stack would come up with no migrations applied and every gated service
    waiting forever. Nothing else surfaces that before a deploy.
    """

    def setUp(self):
        self.launcher = DockerComposeLauncher()

    def _result(self, raw):
        return self.launcher._compose_version_result(raw)

    def test_a_supported_version_is_ok(self):
        result = self._result("5.3.1")

        self.assertEqual(result["level"], OK)
        self.assertIn("5.3.1", result["message"])

    def test_the_v_prefix_is_tolerated(self):
        self.assertEqual(self._result("v5.3.1")["level"], OK)

    def test_a_prerelease_suffix_is_tolerated(self):
        self.assertEqual(self._result("5.3.0-rc.2")["level"], OK)

    def test_an_older_plugin_fails(self):
        result = self._result("2.29.7")

        self.assertEqual(result["level"], FAIL)
        self.assertIn("never start", result["message"])
        self.assertIn("5.3.0", result["fix"])

    def test_the_boundary_version_is_accepted(self):
        self.assertEqual(self._result("5.3.0")["level"], OK)

    def test_the_version_just_below_is_refused(self):
        self.assertEqual(self._result("5.2.9")["level"], FAIL)

    def test_unreadable_output_warns_rather_than_guessing(self):
        for raw in ("", "   ", "not-a-version"):
            with self.subTest(raw=raw):
                self.assertEqual(self._result(raw)["level"], WARN)

    def test_a_two_part_version_means_dot_zero(self):
        """(5, 3) compares as LESS than (5, 3, 0), so it must be padded."""
        self.assertEqual(self.launcher._parse_compose_version("5.3"), (5, 3, 0))
        self.assertEqual(self._result("5.3")["level"], OK)

    def test_a_single_component_version_is_padded_too(self):
        self.assertEqual(self.launcher._parse_compose_version("6"), (6, 0, 0))
        self.assertEqual(self._result("6")["level"], OK)


class UnmanagedStackTopologyTests(unittest.TestCase):
    """A DjangoLux stack with no Composer service has no update path at all."""

    def _topology(self, services):
        launcher = DockerComposeLauncher()
        launcher.services = services
        return launcher._check_topology()

    def test_a_stack_with_no_composer_service_fails(self):
        result = self._topology(["web", "celery", "db", "dlux-updater"])

        self.assertEqual(result["level"], FAIL)
        self.assertIn("no update path", result["message"])
        self.assertIn("--fix", result["fix"])

    def test_the_hardened_trio_is_still_ok(self):
        result = self._topology(
            ["web", "composer-agent", "composer-executor", "docker-socket-proxy"])
        self.assertEqual(result["level"], OK)


class DluxRuntimeMountTests(unittest.TestCase):
    def setUp(self):
        self.launcher = DockerComposeLauncher()

    def _mounts(self, definition):
        model = json.dumps({"services": {"composer-executor": definition}})
        with patch.object(self.launcher, "run_docker_compose", return_value=(True, model, "")):
            return self.launcher._mounts_dlux_runtime("composer-executor")

    def test_a_named_volume_mount_is_recognized(self):
        self.assertTrue(self._mounts(
            {"volumes": [{"type": "volume", "source": "dlux_runtime",
                          "target": "/opt/dlux-runtime"}]}))

    def test_a_project_prefixed_volume_name_is_recognized(self):
        """`docker compose config` reports the volume with the project prefix."""
        self.assertTrue(self._mounts(
            {"volumes": [{"type": "volume", "source": "myproject_dlux_runtime",
                          "target": "/opt/dlux-runtime"}]}))

    def test_short_syntax_is_recognized(self):
        self.assertTrue(self._mounts({"volumes": ["dlux_runtime:/opt/dlux-runtime:rw"]}))

    def test_an_unrelated_mount_is_not_a_match(self):
        self.assertFalse(self._mounts({"volumes": ["static:/app/staticfiles:rw"]}))

    def test_no_volumes_at_all_is_not_a_match(self):
        self.assertFalse(self._mounts({}))

    def test_an_unreadable_model_is_unknown_rather_than_a_failure(self):
        with patch.object(self.launcher, "run_docker_compose", return_value=(False, "", "boom")):
            self.assertIsNone(self.launcher._mounts_dlux_runtime("composer-executor"))

    def test_a_service_the_model_does_not_define_is_unknown(self):
        model = json.dumps({"services": {"web": {}}})
        with patch.object(self.launcher, "run_docker_compose", return_value=(True, model, "")):
            self.assertIsNone(self.launcher._mounts_dlux_runtime("composer-executor"))


class ResidentCommandTests(unittest.TestCase):
    def setUp(self):
        self.launcher = DockerComposeLauncher()

    def _check(self, agent=None, executor=None, compose_ok=True):
        services = {}
        if agent is not None:
            services["composer-agent"] = {"command": agent}
        if executor is not None:
            services["composer-executor"] = {"command": executor}
        model = json.dumps({"services": services})
        with patch.object(self.launcher, "run_docker_compose", return_value=(compose_ok, model, "")):
            return self.launcher._check_resident_commands()

    def test_the_flat_form_found_on_a_live_decrees_stack_fails(self):
        result = self._check(
            agent=["agent", "--trigger-file", "/opt/dlux-runtime/state/image-update-request.json"],
            executor=["executor", "--socket", "/run/composer-exec/composer-exec.sock"],
        )
        self.assertEqual(result["level"], FAIL)
        self.assertIn("composer-agent", result["message"])
        self.assertIn("composer-executor", result["message"])
        self.assertIn("--fix", result["fix"])

    def test_the_nested_form_is_ok(self):
        result = self._check(
            agent=["agent", "run", "--interval", "2"],
            executor=["executor", "run", "--socket", "/run/x.sock"],
        )
        self.assertEqual(result["level"], OK)

    def test_a_bare_role_with_no_subcommand_fails(self):
        self.assertEqual(self._check(executor=["executor"])["level"], FAIL)

    def test_a_string_command_is_read_too(self):
        self.assertEqual(self._check(agent="agent --interval 2")["level"], FAIL)

    def test_a_custom_command_is_not_second_guessed(self):
        self.assertEqual(self._check(agent=["python", "-m", "composer", "agent"])["level"], OK)

    def _run(self, fix, after):
        launcher = DockerComposeLauncher()
        launcher.composer_version = "1.4.0"
        failing = {"level": FAIL, "name": "resident-commands", "message": "flat"}
        with (
            patch.object(launcher, "run_command", return_value=(True, "27.0\n", "")),
            patch.object(launcher, "discover_services", side_effect=lambda silent=False: setattr(launcher, "services", ["web", "composer-agent", "composer-executor"]) or True),
            patch.object(launcher, "plaintext_env_candidates", return_value=["/x/.env"]),
            patch.object(launcher, "parse_env_file", return_value={"SECRET_KEY": "x"}),
            patch.object(launcher, "required_compose_vars", return_value=set()),
            patch.object(launcher, "run_docker_compose", return_value=(True, "1.4.0\n", "")),
            patch.object(launcher, "_check_resident_commands", side_effect=[failing, after]),
            patch.object(launcher, "_maybe_fix", return_value=[{"level": OK, "name": "fix:resident-block", "message": "ok"}]),
            patch("composer.checkup.compose_files.os.path.exists", return_value=True),
            patch("sys.stdout", new_callable=io.StringIO),
        ):
            return launcher.run_checkup(_args(fix=fix))

    def test_a_repaired_flat_command_does_not_fail_check_fix(self):
        ok = {"level": OK, "name": "resident-commands", "message": "nested"}
        self.assertEqual(self._run(fix=True, after=ok), 0)

    def test_a_flat_command_the_fix_did_not_repair_still_fails(self):
        still = {"level": FAIL, "name": "resident-commands", "message": "flat"}
        self.assertEqual(self._run(fix=True, after=still), 1)

    def test_an_unreadable_model_reports_nothing(self):
        self.assertIsNone(self._check(compose_ok=False))
        with patch.object(self.launcher, "run_docker_compose", return_value=(True, "1.2.6\n", "")):
            self.assertIsNone(self.launcher._check_resident_commands())


class DockerProxyCheckTests(unittest.TestCase):
    def setUp(self):
        self.launcher = DockerComposeLauncher()
        self.launcher.services = ["web", "composer-agent", "docker-socket-proxy"]

    def _check(self, environment, compose_ok=True):
        model = json.dumps({"services": {"docker-socket-proxy": {"environment": environment}}})
        with patch.object(self.launcher, "run_docker_compose", return_value=(compose_ok, model, "")):
            return self.launcher._check_docker_proxy()

    def test_the_agent_only_proxy_fails(self):
        result = self._check({"CONTAINERS": "1", "POST": "1", "EXEC": "1"})
        self.assertEqual(result["level"], FAIL)
        self.assertIn("POST=1", result["message"])
        self.assertIn("EXEC=1", result["message"])
        self.assertIn("--fix", result["fix"])

    def test_the_hardened_proxy_is_ok(self):
        result = self._check({"CONTAINERS": "1", "POST": "0", "EXEC": "0"})
        self.assertEqual(result["level"], OK)

    def test_unset_switches_are_off(self):
        self.assertEqual(self._check({"CONTAINERS": "1"})["level"], OK)

    def test_list_form_and_word_values_are_read(self):
        self.assertEqual(self._check(["POST=true", "EXEC=0"])["level"], FAIL)
        self.assertEqual(self._check(["POST=false", "EXEC=no"])["level"], OK)

    def test_no_proxy_or_unreadable_model_reports_nothing(self):
        self.assertIsNone(self._check({"POST": "1"}, compose_ok=False))
        self.launcher.services = ["web"]
        self.assertIsNone(self._check({"POST": "1"}))

    def test_a_read_only_proxy_beside_an_executor_fails_on_dlux_1_18(self):
        """Its container inspect hands composer-agent every service's environment, and the
        DjangoLux 1.18.0 stack contract lets only composer-executor mount the Docker socket."""
        self.launcher.services = ["web", "composer-agent", "composer-executor", "docker-socket-proxy"]
        with patch.object(self.launcher, "_stack_on_dlux", return_value=True) as gate:
            result = self._check({"CONTAINERS": "1", "POST": "0", "EXEC": "0"})
        gate.assert_called_once_with((1, 18, 0))
        self.assertEqual(result["level"], FAIL)
        self.assertIn("environment", result["message"])
        self.assertIn("only composer-executor may mount", result["message"])
        self.assertIn("check --fix", result["fix"])

    def test_a_read_only_proxy_beside_an_executor_warns_before_dlux_1_18(self):
        self.launcher.services = ["web", "composer-agent", "composer-executor", "docker-socket-proxy"]
        with patch.object(self.launcher, "_stack_on_dlux", return_value=False):
            result = self._check({"CONTAINERS": "1", "POST": "0", "EXEC": "0"})
        self.assertEqual(result["level"], WARN)
        self.assertNotIn("only composer-executor may mount", result["message"])
        self.assertIn("check --fix", result["fix"])

    def test_a_writable_proxy_beside_an_executor_still_fails(self):
        self.launcher.services = ["web", "composer-agent", "composer-executor", "docker-socket-proxy"]
        with patch.object(self.launcher, "_stack_on_dlux", return_value=False):
            self.assertEqual(self._check({"POST": "1"})["level"], FAIL)

    def test_a_hardened_stack_without_a_proxy_reports_nothing(self):
        self.launcher.services = ["web", "composer-agent", "composer-executor"]
        self.assertIsNone(self._check({}))


class StackOnDluxTests(unittest.TestCase):
    def setUp(self):
        self.launcher = DockerComposeLauncher()

    def _gate(self, running, configured):
        with (
            patch.object(self.launcher, "_running_dlux_version", return_value=running),
            patch.object(self.launcher, "_configured_dlux_version", return_value=("img", configured)) as image,
        ):
            return self.launcher._stack_on_dlux((1, 18, 0)), image.called

    def test_the_running_release_decides_first(self):
        self.assertEqual(self._gate((1, 18, 0), None), (True, False))

    def test_an_older_running_release_falls_back_to_the_named_image(self):
        self.assertEqual(self._gate((1, 17, 4), (1, 18, 0)), (True, True))
        self.launcher = DockerComposeLauncher()
        self.assertEqual(self._gate((1, 17, 4), (1, 17, 4)), (False, True))

    def test_an_unknown_version_is_no(self):
        self.assertEqual(self._gate(None, None), (False, True))

    def test_a_prerelease_counts(self):
        from composer.agent_installer import parse_dlux_version
        self.assertEqual(self._gate(parse_dlux_version("1.18.0b1"), None), (True, False))



class CheckupRunTests(unittest.TestCase):
    def setUp(self):
        """A run writes its record in the project folder, which must not be this checkout."""
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.addCleanup(os.chdir, os.getcwd())
        os.chdir(folder.name)

    def test_failing_docker_yields_nonzero_exit(self):
        launcher = DockerComposeLauncher()
        with (
            patch.object(launcher, "run_command", return_value=(False, "", "no docker")),
            patch("sys.stdout", new_callable=io.StringIO),
        ):
            code = launcher.run_checkup(_args())
        self.assertEqual(code, 1)

    def test_clean_stack_exits_zero(self):
        launcher = DockerComposeLauncher()
        launcher.composer_version = "1.2.6"
        with (
            patch.object(launcher, "run_command", return_value=(True, "27.0\n", "")),
            patch.object(launcher, "discover_services", side_effect=lambda silent=False: setattr(launcher, "services", ["web", "composer-agent", "docker-socket-proxy"]) or True),
            patch.object(launcher, "plaintext_env_candidates", return_value=["/x/.env"]),
            patch.object(launcher, "parse_env_file", return_value={"SECRET_KEY": "x"}),
            patch.object(launcher, "required_compose_vars", return_value=set()),
            patch.object(launcher, "run_docker_compose", return_value=(True, "1.2.6\n", "")),
            patch("composer.checkup.compose_files.os.path.exists", return_value=True),
            patch("sys.stdout", new_callable=io.StringIO),
        ):
            code = launcher.run_checkup(_args())
        self.assertEqual(code, 0)

    def test_fix_routes_legacy_topology_through_enable_agent(self):
        launcher = DockerComposeLauncher()
        launcher.composer_version = "1.2.5"
        with (
            patch.object(launcher, "run_command", return_value=(True, "27.0\n", "")),
            patch.object(launcher, "discover_services", side_effect=lambda silent=False: setattr(launcher, "services", ["web", "composer-updater", "docker-socket-proxy"]) or True),
            patch.object(launcher, "plaintext_env_candidates", return_value=[]),
            patch.object(launcher, "required_compose_vars", return_value=set()),
            patch.object(launcher, "run_docker_compose", return_value=(False, "", "")),
            patch("composer.checkup.compose_files.os.path.exists", return_value=True),
            patch("composer.confirmation.confirm", return_value=True),
            patch("composer.agent_installer.enable_agent", return_value={"backup_root": "/x/.xclude/b"}) as enable,
            patch("composer.agent_installer.enable_executor", return_value={"backup_root": "/x/.xclude/h"}) as harden,
            patch("sys.stdout", new_callable=io.StringIO),
        ):
            launcher.run_checkup(_args(fix=True))
        enable.assert_called_once()
        # agent enable lands on the hardened topology itself.
        harden.assert_not_called()

    def test_fix_hardens_agent_topology_through_enable_executor(self):
        launcher = DockerComposeLauncher()
        launcher.composer_version = "1.2.5"
        with (
            patch.object(launcher, "run_command", return_value=(True, "27.0\n", "")),
            patch.object(
                launcher,
                "discover_services",
                side_effect=lambda silent=False: setattr(
                    launcher, "services", ["web", "composer-agent", "docker-socket-proxy"]
                )
                or True,
            ),
            patch.object(launcher, "plaintext_env_candidates", return_value=[]),
            patch.object(launcher, "required_compose_vars", return_value=set()),
            patch.object(launcher, "run_docker_compose", return_value=(False, "", "")),
            patch("composer.checkup.compose_files.os.path.exists", return_value=True),
            patch("composer.confirmation.confirm", return_value=True),
            patch(
                "composer.agent_installer.enable_executor",
                return_value={"backup_root": "/x/.xclude/h"},
            ) as harden,
            patch("composer.agent_installer.enable_agent") as legacy,
            patch("sys.stdout", new_callable=io.StringIO),
        ):
            launcher.run_checkup(_args(fix=True))
        harden.assert_called_once()  # check --fix runs executor enable
        legacy.assert_not_called()  # not the legacy path (agent already present)

    def test_fix_adds_missing_secrets_read_cap_on_hardened_stack(self):
        launcher = DockerComposeLauncher()
        launcher.services = ["web", "composer-agent", "composer-executor", "docker-socket-proxy"]
        launcher.active_compose_files = ["compose.yml"]
        calls = []

        def fake_enable_executor(path, compose_file="", apply=False, **kw):
            calls.append(apply)
            return {"files": ["compose.yml"]} if not apply else {"backup_root": "/x/.xclude/cap"}

        with (
            patch("composer.agent_installer.enable_executor", side_effect=fake_enable_executor),
            patch(
                "composer.proxy_cleanup.inspect_legacy_proxy_routes",
                return_value={"unsupported": [], "recognized": []},
            ),
            patch("composer.confirmation.confirm", return_value=True),
        ):
            fixes = launcher._maybe_fix(_args(fix=True), [])

        self.assertIn(True, calls)  # applied the repair
        self.assertTrue(
            any(f["name"] == "fix:resident-block" and f["level"] == OK for f in fixes)
        )

    def test_fix_adds_missing_restart_labels(self):
        launcher = DockerComposeLauncher()
        launcher.services = ["web", "celery", "composer-agent", "composer-executor"]
        launcher.active_compose_files = ["compose.yml"]
        calls = []

        def fake_labels(path, compose_file="", apply=False, **kw):
            calls.append(apply)
            return {"files": ["compose.yml"]} if not apply else {"backup_root": "/x/.xclude/labels", "files": ["compose.yml"]}

        with (
            patch("composer.agent_installer.normalize_restart_labels", side_effect=fake_labels),
            patch("composer.agent_installer.enable_executor", return_value={"files": []}),
            patch("composer.agent_installer.migrate_dlux_updater", return_value={"files": []}),
            patch(
                "composer.proxy_cleanup.inspect_legacy_proxy_routes",
                return_value={"unsupported": [], "recognized": []},
            ),
            patch("composer.confirmation.confirm", return_value=True),
        ):
            fixes = launcher._maybe_fix(_args(fix=True), [])

        self.assertIn(True, calls)
        self.assertTrue(any(f["name"] == "fix:restart-labels" for f in fixes))

    def test_fix_normalizes_dev_override_when_dev_mode_is_active(self):
        launcher = DockerComposeLauncher()
        launcher.services = ["web", "celery", "dlux-updater", "composer-agent", "composer-executor"]
        launcher.active_compose_files = ["compose.yml", "compose.dev.yml"]
        calls = []

        def fake_dev(path, compose_file="", base_file="", apply=False, **kw):
            calls.append((compose_file, base_file, apply))
            return {"files": ["compose.dev.yml"]} if not apply else {
                "backup_root": "/x/.xclude/dev",
                "files": ["compose.dev.yml"],
            }

        with (
            patch("composer.agent_installer.migrate_dlux_dev_override", side_effect=fake_dev),
            patch("composer.agent_installer.migrate_dlux_init_containers", return_value={"files": []}),
            patch("composer.agent_installer.enable_executor", return_value={"files": []}),
            patch("composer.agent_installer.migrate_dlux_updater", return_value={"files": []}),
            patch("composer.agent_installer.normalize_restart_labels", return_value={"files": []}),
            patch.object(launcher, "run_command", return_value=(True, "5.5.0", "")),
            patch.object(launcher, "_dlux_runtime_version", return_value=(1, 8, 0)),
            patch(
                "composer.proxy_cleanup.inspect_legacy_proxy_routes",
                return_value={"unsupported": [], "recognized": []},
            ),
            patch("composer.confirmation.confirm", return_value=True),
        ):
            fixes = launcher._maybe_fix(_args(fix=True, dev=True), [])

        self.assertIn(("compose.dev.yml", "compose.yml", True), calls)
        self.assertTrue(any(f["name"] == "fix:dev-compose" for f in fixes))

    def test_fix_migrates_legacy_dlux_updater_command(self):
        launcher = DockerComposeLauncher()
        launcher.services = ["web", "dlux-updater", "composer-agent", "composer-executor", "docker-socket-proxy"]
        launcher.active_compose_files = ["compose.yml"]
        calls = []

        def fake_migrate(path, compose_file="", apply=False, **kw):
            calls.append(apply)
            return {"files": ["compose.yml"]} if not apply else {"backup_root": "/x/.xclude/upd"}

        with (
            patch("composer.agent_installer.migrate_dlux_updater", side_effect=fake_migrate),
            patch("composer.agent_installer.dlux_runtime_migration_floor", return_value=(1, 6, 2)),
            patch("composer.agent_installer.enable_executor", return_value={"files": []}),
            patch.object(launcher, "_dlux_runtime_version", return_value=(1, 6, 2)),
            patch(
                "composer.proxy_cleanup.inspect_legacy_proxy_routes",
                return_value={"unsupported": [], "recognized": []},
            ),
            patch("composer.confirmation.confirm", return_value=True),
        ):
            fixes = launcher._maybe_fix(_args(fix=True), [])

        self.assertIn(True, calls)  # applied
        self.assertTrue(
            any(f["name"] == "fix:dlux-updater-runtime" and f["level"] == OK for f in fixes)
        )

    def test_fix_defers_updater_migration_when_image_is_too_old(self):
        launcher = DockerComposeLauncher()
        launcher.services = ["web", "dlux-updater", "composer-agent", "composer-executor", "docker-socket-proxy"]
        launcher.active_compose_files = ["compose.yml"]

        with (
            patch("composer.agent_installer.migrate_dlux_updater", return_value={"files": ["compose.yml"]}),
            patch("composer.agent_installer.dlux_runtime_migration_floor", return_value=(1, 6, 2)),
            patch("composer.agent_installer.enable_executor", return_value={"files": []}),
            patch.object(launcher, "_dlux_runtime_version", return_value=(1, 5, 11)),
            patch(
                "composer.proxy_cleanup.inspect_legacy_proxy_routes",
                return_value={"unsupported": [], "recognized": []},
            ),
            patch("composer.confirmation.confirm", return_value=True),
        ):
            fixes = launcher._maybe_fix(_args(fix=True), [])

        # Blocked: surfaced as a WARN, never applied (no fix:dlux-updater-runtime OK).
        self.assertTrue(any(
            f["name"] == "dlux-updater-runtime" and f["level"] == WARN
            and "update the project image" in f["message"].lower() for f in fixes
        ))
        self.assertFalse(any(f["name"] == "fix:dlux-updater-runtime" for f in fixes))

    def test_fix_uses_smtp_relay_module_floor(self):
        launcher = DockerComposeLauncher()
        launcher.services = ["web", "smtp-relay", "composer-agent", "composer-executor"]
        launcher.active_compose_files = ["compose.yml"]

        with (
            patch("composer.agent_installer.migrate_dlux_updater", return_value={"files": ["compose.yml"]}),
            patch("composer.agent_installer.dlux_runtime_migration_floor", return_value=(1, 7, 0)),
            patch("composer.agent_installer.enable_executor", return_value={"files": []}),
            patch.object(launcher, "_dlux_runtime_version", return_value=(1, 6, 2)),
            patch(
                "composer.proxy_cleanup.inspect_legacy_proxy_routes",
                return_value={"unsupported": [], "recognized": []},
            ),
            patch("composer.confirmation.confirm", return_value=True),
        ):
            fixes = launcher._maybe_fix(_args(fix=True), [])

        self.assertTrue(any(
            f["name"] == "dlux-updater-runtime" and f["level"] == WARN
            and "1.7.0" in f["message"] for f in fixes
        ))
        self.assertFalse(any(f["name"] == "fix:dlux-updater-runtime" for f in fixes))

    def test_fix_removes_obsolete_services(self):
        launcher = DockerComposeLauncher()
        launcher.services = ["web", "composer-agent", "docker-socket-proxy", "pgadmin", "db_backup"]
        launcher.active_compose_files = ["compose.yml"]
        outcome = {
            "removed_services": ["db_backup", "pgadmin"],
            "proxy_files": [],
            "backup_root": "/x/.xclude/check",
            "container_cleanup_applied": True,
            "postflight_verified": True,
            "preserved_volumes": [],
            "proxy_candidates_validated": [],
            "proxy_services_reloaded": [],
            "proxy_services_restarted": [],
        }
        with (
            patch.object(launcher, "plaintext_env_candidates", return_value=[]),
            patch.object(launcher, "build_compose_env", return_value={}),
            patch("composer.confirmation.confirm", return_value=True),
            patch("composer.stack_cleanup.remove_obsolete_services", return_value=outcome) as remove,
        ):
            fixes = launcher._maybe_fix(_args(fix=True), [])

        remove.assert_called_once_with(".", ["compose.yml"], environment={}, services=["db_backup", "pgadmin"], takes_its_file=ANY)
        self.assertEqual(fixes[0]["level"], OK)
        self.assertIn("db_backup, pgadmin", fixes[0]["message"])

    def test_fix_fails_when_detected_service_cannot_be_located(self):
        launcher = DockerComposeLauncher()
        launcher.services = ["web", "composer-agent", "pgadmin"]
        launcher.active_compose_files = ["compose.yml"]
        outcome = {
            "removed_services": [],
            "proxy_files": [],
            "backup_root": "",
            "container_cleanup_applied": False,
            "postflight_verified": False,
            "preserved_volumes": [],
            "proxy_candidates_validated": [],
            "proxy_services_reloaded": [],
            "proxy_services_restarted": [],
        }
        with (
            patch.object(launcher, "plaintext_env_candidates", return_value=[]),
            patch.object(launcher, "build_compose_env", return_value={}),
            patch("composer.confirmation.confirm", return_value=True),
            patch("composer.stack_cleanup.remove_obsolete_services", return_value=outcome),
        ):
            fixes = launcher._maybe_fix(_args(fix=True), [])

        self.assertEqual(fixes[0]["level"], FAIL)
        self.assertIn("pgadmin", fixes[0]["message"])

    def test_fix_repairs_proxy_only_already_migrated_stack(self):
        launcher = DockerComposeLauncher()
        launcher.services = ["web", "composer-agent", "docker-socket-proxy", "caddy"]
        launcher.active_compose_files = ["compose.yml"]
        outcome = {
            "removed_services": [],
            "proxy_files": [".proxy/Caddyfile"],
            "backup_root": "/x/.xclude/check",
            "container_cleanup_applied": False,
            "postflight_verified": True,
            "preserved_volumes": [],
            "proxy_candidates_validated": ["caddy"],
            "proxy_services_reloaded": ["caddy"],
            "proxy_services_restarted": [],
        }
        with (
            patch.object(launcher, "plaintext_env_candidates", return_value=[]),
            patch.object(launcher, "build_compose_env", return_value={}),
            patch(
                "composer.proxy_cleanup.inspect_legacy_proxy_routes",
                return_value={
                    "recognized": [".proxy/Caddyfile"],
                    "unsupported": [],
                },
            ),
            patch("composer.confirmation.confirm", return_value=True),
            patch("composer.stack_cleanup.remove_obsolete_services", return_value=outcome) as remove,
        ):
            fixes = launcher._maybe_fix(_args(fix=True), [])

        remove.assert_called_once_with(".", ["compose.yml"], environment={}, services=[], takes_its_file=ANY)
        self.assertEqual(fixes[0]["level"], OK)
        self.assertIn("reloaded caddy", fixes[0]["message"])

    def test_fix_declined_does_not_call_enable_agent(self):
        launcher = DockerComposeLauncher()
        launcher.services = ["web", "composer-updater", "docker-socket-proxy"]
        with (
            patch("composer.confirmation.confirm", return_value=False),
            patch("composer.agent_installer.enable_agent") as enable,
        ):
            fixes = launcher._maybe_fix(_args(fix=True), [])
        enable.assert_not_called()
        self.assertEqual(fixes[0]["level"], WARN)

    def test_json_output_is_emitted(self):
        launcher = DockerComposeLauncher()
        with (
            patch.object(launcher, "run_command", return_value=(False, "", "no docker")),
            patch("sys.stdout", new_callable=io.StringIO) as out,
        ):
            launcher.run_checkup(_args(json=True))
        self.assertIn('"results"', out.getvalue())

    def test_fix_failure_yields_nonzero_exit(self):
        launcher = DockerComposeLauncher()
        launcher.composer_version = "1.2.6"
        with (
            patch.object(launcher, "run_command", return_value=(True, "27.0\n", "")),
            patch.object(
                launcher,
                "discover_services",
                side_effect=lambda silent=False: setattr(
                    launcher,
                    "services",
                    ["web", "composer-agent", "docker-socket-proxy", "pgadmin"],
                )
                or True,
            ),
            patch.object(launcher, "plaintext_env_candidates", return_value=[]),
            patch.object(launcher, "required_compose_vars", return_value=set()),
            patch.object(launcher, "run_docker_compose", return_value=(True, "1.2.6\n", "")),
            patch("composer.checkup.compose_files.os.path.exists", return_value=True),
            patch("composer.confirmation.confirm", return_value=True),
            patch(
                "composer.stack_cleanup.remove_obsolete_services",
                side_effect=StackCleanupError("invalid"),
            ),
            patch("sys.stdout", new_callable=io.StringIO),
        ):
            code = launcher.run_checkup(_args(fix=True))

        self.assertEqual(code, 1)

    def test_check_is_dispatched_before_flat_arguments(self):
        launcher = DockerComposeLauncher()
        with (
            patch.object(sys, "argv", ["composer", "check", "--fix"]),
            patch.object(launcher, "run_checkup", return_value=0),
            self.assertRaises(SystemExit) as caught,
        ):
            launcher.run()
        self.assertEqual(caught.exception.code, 0)


if __name__ == "__main__":
    unittest.main()


class StackSchemaCheckTests(unittest.TestCase):
    def setUp(self):
        import tempfile

        self._tmp = tempfile.TemporaryDirectory()
        self._cwd = os.getcwd()
        os.chdir(self._tmp.name)
        self.launcher = DockerComposeLauncher()
        self.launcher.compose_file = None

    def tearDown(self):
        os.chdir(self._cwd)
        self._tmp.cleanup()

    def _write(self, relative, text):
        from pathlib import Path

        path = Path(relative)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")

    def _check(self):
        with patch.object(self.launcher, "plaintext_env_candidates", return_value=[]):
            return self.launcher._check_stack_schema()

    def test_read_stamp_matches_the_djangolux_spellings(self):
        from composer.stack_schema import read_stamp

        self.assertEqual(read_stamp('x:\n  DLUX_STACK_SCHEMA: "3"\n'), 3)
        self.assertEqual(read_stamp('LABEL org.dlux.stack-schema="4"'), 4)
        self.assertEqual(read_stamp("#!/bin/sh\n# dlux stack schema 5\n"), 5)
        self.assertEqual(read_stamp("<!-- dlux stack schema 6 -->"), 6)
        self.assertIsNone(read_stamp("# composer-wrapper: 3\n"))

    def test_unstamped_stack_is_informational(self):
        self._write("compose.yml", "services: {}\n")
        self._write("Dockerfile", "FROM python\n")
        result = self._check()
        self.assertEqual(result["level"], OK)
        self.assertIn("predate", result["message"])

    def test_agreeing_stamps_pass_and_count_unstamped_files(self):
        self._write("compose.yml", 'x-environment: &de\n  DLUX_STACK_SCHEMA: "2"\n')
        self._write("Dockerfile", 'LABEL org.dlux.stack-schema="2"\n')
        self._write("gunicorn.py", "workers = 3\n")
        result = self._check()
        self.assertEqual(result["level"], OK)
        self.assertIn("schema 2", result["message"])
        self.assertIn("1 other file(s) unstamped", result["message"])

    def test_disagreeing_stamps_warn_and_name_the_files(self):
        self._write("compose.yml", 'x-environment: &de\n  DLUX_STACK_SCHEMA: "3"\n')
        self._write(".proxy/Caddyfile", "# dlux stack schema 2\n")
        result = self._check()
        self.assertEqual(result["level"], WARN)
        self.assertIn("2: .proxy/Caddyfile", result["message"])
        self.assertIn("3: compose.yml", result["message"])

    def test_stamped_files_without_a_compose_stamp_warn(self):
        self._write("compose.yml", "services: {}\n")
        self._write("entrypoint.sh", "#!/bin/sh\n# dlux stack schema 2\n")
        result = self._check()
        self.assertEqual(result["level"], WARN)
        self.assertIn('DLUX_STACK_SCHEMA: "2"', result["fix"])

    def test_the_secrets_file_in_use_is_read(self):
        from pathlib import Path

        self._write("compose.yml", 'x-environment: &de\n  DLUX_STACK_SCHEMA: "2"\n')
        self._write(".secrets/.env", "# dlux stack schema 1\nX=1\n")
        with patch.object(self.launcher, "plaintext_env_candidates", return_value=[Path(".secrets/.env")]):
            result = self.launcher._check_stack_schema()
        self.assertEqual(result["level"], WARN)
        self.assertIn(".secrets/.env", result["message"])


class ProxyRepairEnvironmentTests(unittest.TestCase):
    """Each repair that recreates the proxy resolves the stack with the secrets file, not only this process."""

    def setUp(self):
        holder = tempfile.TemporaryDirectory()
        self.addCleanup(holder.cleanup)
        previous = os.getcwd()
        os.chdir(holder.name)
        self.addCleanup(os.chdir, previous)
        Path(".secrets").mkdir()
        Path(".secrets/.env").write_text("CADDY_SITE=from-the-file\n", encoding="utf-8")

    def _environment(self, module, apply, **plan):
        launcher = DockerComposeLauncher()
        outcome = {"applied": True, "files": [], "recreated": [], "override": "", "backup_root": "/x"}
        with (
            patch.dict(os.environ, {"CADDY_SITE": "from-the-start"}),
            patch.object(launcher, "_agent_running", return_value=True),
            patch.object(launcher, "_resident_agent_version", return_value="9.0.0"),
            patch(f"composer.{module}.migrate", return_value=outcome) as migrate,
        ):
            getattr(launcher, apply)(plan, [])
        return migrate.call_args.kwargs["environment"]

    def test_every_proxy_repair_reads_the_secrets_file(self):
        for module, apply, plan in (
            ("maintenance_migration", "_apply_maintenance_page",
             {"maintenance_legacy": True, "maintenance_unpublished": False}),
            ("media_migration", "_apply_stored_files", {"media_exposed": False, "media_headers": [".proxy/Caddyfile"]}),
            ("send_files", "_apply_send_files", {"send_files": [".proxy/Caddyfile"]}),
        ):
            with self.subTest(module):
                self.assertEqual(self._environment(module, apply, **plan)["CADDY_SITE"], "from-the-file")

    def test_the_file_a_start_loads_is_the_one_that_is_read(self):
        Path(".env").write_text("TZ=UTC\n", encoding="utf-8")
        Path("compose.yml").write_text("services:\n  web:\n    image: ${CADDY_SITE}\n", encoding="utf-8")
        launcher = DockerComposeLauncher()
        launcher.active_compose_files = ["compose.yml"]
        with patch.dict(os.environ):
            os.environ.pop("CADDY_SITE", None)
            self.assertEqual(launcher._compose_env_with_secrets()["CADDY_SITE"], "from-the-file")
            self.assertNotIn("CADDY_SITE", os.environ, "read, not loaded")
            self.assertTrue(launcher.resolve_secrets()[0])
            self.assertEqual(launcher.secrets_source, ".secrets/.env")

    def test_an_answer_of_this_run_and_the_development_values_come_last(self):
        Path(".env").write_text("CADDY_SITE=another-file\nDEBUG=False\nNGINX_PORT=80\n", encoding="utf-8")
        launcher = DockerComposeLauncher()
        launcher._written_secrets = {"CADDY_SITE": "answered"}
        self.assertEqual(launcher._compose_env_with_secrets()["CADDY_SITE"], "answered")
        launcher.dev_mode = True
        environment = launcher._compose_env_with_secrets()
        self.assertEqual((environment["DEBUG"], environment["NGINX_PORT"]), ("True", "81"))
