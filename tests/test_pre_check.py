"""The check before every start: repairs what is safe, stops on what is certain to fail, reports the rest."""

import contextlib
import io
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from composer import media_migration, pre_check, stack_files
from composer.launcher import DockerComposeLauncher
from composer.stack_schema import read_stamps
from tests.test_send_files import CADDY as BARE_CADDY, COMPOSE, NGINX as BARE_NGINX

# With the serving headers of schema 4, so the only thing they lack is what schema 6 adds.
CADDY, NGINX = media_migration.harden(BARE_CADDY, "caddy"), media_migration.harden(BARE_NGINX, "nginx")

IMAGE = "registry.example/app:2"


class ModeTests(unittest.TestCase):
    def test_on_unless_told_otherwise(self):
        self.assertEqual(pre_check.resolve(False, {}), "on")
        self.assertEqual(pre_check.resolve(True, {"COMPOSER_PRE_CHECK": "on"}), "off")
        for value in ("on", "report", "off", " Report "):
            self.assertEqual(pre_check.resolve(False, {"COMPOSER_PRE_CHECK": value}), value.strip().lower())

    def test_a_wrong_value_deploys_nothing(self):
        with self.assertRaisesRegex(pre_check.PreCheckError, "nothing was deployed"):
            pre_check.resolve(False, {"COMPOSER_PRE_CHECK": "yes"})

    def test_which_runs_are_judged(self):
        for change, expected in (({}, "on"), ({"dev_mode": True}, "off"), ({"build_images": True}, "off"),
                                 ({"down_mode": True}, "off"), ({"restart_mode": True}, "off"),
                                 ({"pin_resident": {}}, "off"), ({"skip_pre_check": True}, "off")):
            launcher = DockerComposeLauncher()
            for name, value in change.items():
                setattr(launcher, name, value)
            with self.subTest(change), patch.dict(os.environ, {"COMPOSER_PRE_CHECK": ""}):
                launcher.resolve_pre_check()
                self.assertEqual(launcher.pre_check_mode, expected)

    def test_every_step_has_words_and_none_is_drastic(self):
        keys = [step.key for step in pre_check._STEPS]
        self.assertTrue(set(keys) <= set(stack_files.REPAIRS))
        for drastic in ("retire_celery", "obsolete", "redis_files", "media_exposed", "admin_pass_files", "front_proxy_files"):
            self.assertNotIn(drastic, keys)


class StageTests(unittest.TestCase):
    def setUp(self):
        holder = tempfile.TemporaryDirectory()
        self.addCleanup(holder.cleanup)
        self.root = Path(holder.name).resolve()
        (self.root / ".proxy").mkdir()
        for name, text in (("compose.yml", COMPOSE), (".proxy/Caddyfile", CADDY), (".proxy/default.conf.template", NGINX)):
            (self.root / name).write_text(text, encoding="utf-8")
        previous = os.getcwd()
        os.chdir(self.root)
        self.addCleanup(os.chdir, previous)

    def stamp(self, schema, *, celery=False):
        text = COMPOSE.replace('"5"', f'"{schema}"')
        (self.root / "compose.yml").write_text(text.replace("worker:", "celery:") if celery else text, encoding="utf-8")

    def stage(self, *, requires=None, dlux=(1, 19, 0), label="6", proxy="ok", **state):
        """Run the stage for an app image that states ``requires``; ``send_files`` writes for real, Docker is stood in for."""
        launcher = DockerComposeLauncher()
        state_restarts = state.pop("restarts_database", None)
        launcher.services = ["web", "worker", "caddy"]
        launcher.active_compose_files = ["compose.yml"]
        launcher.pre_check_mode = state.pop("mode", "on")
        environment = state.pop("environment", {})
        for name, value in state.items():
            setattr(launcher, name, value)
        launcher.compose_config_images = lambda: [IMAGE]
        launcher.app_image_target = lambda: (IMAGE, ["web"])
        launcher.image_labels = lambda image: {"org.dlux.stack-schema": label}
        launcher._image_requirements_cache = {IMAGE: requires or {"version": "1.19.0", "stack_schema": ">=5", "composer": ">=1.0.0"}}
        launcher._running_dlux_version = lambda: dlux
        launcher._configured_dlux_version = lambda: (IMAGE, dlux)
        launcher._compose_env_with_secrets = lambda: {}
        launcher.discover_services = lambda silent=False: True
        launcher._check_proxy_config = lambda: {"level": proxy, "message": "caddy rejects it.", "fix": "Fix it."}
        launcher.run_command = lambda command, **_kwargs: (_ for _ in ()).throw(AssertionError(command))
        launcher.compose_config_json = lambda: {"services": {"db": {"environment": {"POSTGRES_DB": "x"}}}}
        restarts = state_restarts
        if restarts is not None:
            launcher.restamp_restarts_database = lambda: restarts

        def write(root, sources, updates, **_kwargs):
            from composer.stack_schema import write_updates

            write_updates(root, updates, root / ".xclude" / "t")
            return {"applied": bool(updates), "files": sorted(str(path.relative_to(root)) for path in updates), "recreated": []}

        self.launcher, out = launcher, io.StringIO()
        with patch("composer.media_migration.apply_proxy_updates", side_effect=write), \
                patch.dict(os.environ, environment), contextlib.redirect_stdout(out):
            verdict = launcher.run_pre_check()
        self.said = out.getvalue()
        return verdict

    def snapshot(self):
        return {path: path.read_bytes() for path in self.root.rglob("*") if path.is_file()}

    def test_safe_files_are_repaired_and_the_start_goes_on(self):
        self.assertEqual(self.stage(), (True, ""))
        self.assertIn("X-Dlux-Send-From", (self.root / ".proxy" / "Caddyfile").read_text(encoding="utf-8"))
        self.assertEqual(read_stamps((self.root / "compose.yml").read_text(encoding="utf-8")), [6])
        self.assertIn("downloads sent by the proxy", self.said)
        before = self.snapshot()
        self.assertEqual(self.stage(), (True, ""))
        self.assertEqual((self.snapshot(), self.said), (before, ""))

    def test_an_older_djangolux_gets_nothing_it_does_not_know(self):
        before = self.snapshot()
        self.assertEqual(self.stage(dlux=(1, 18, 10), label="5"), (True, ""))
        self.assertEqual(self.snapshot(), before)

    def test_the_repository_s_files_are_named_not_changed(self):
        (self.root / stack_files.FILENAME).write_text("repository\n", encoding="utf-8")
        before = self.snapshot()
        self.assertEqual(self.stage(), (True, ""))
        self.assertEqual(self.snapshot(), before)
        self.assertIn("Change it in the repository", " ".join(self.launcher.deploy_warnings))

    def test_the_card_changes_nothing_and_is_not_nagged(self):
        before = self.snapshot()
        for state in ({"environment": {"COMPOSER_IN_EXECUTOR": "1"}}, {"active_version_file": "/x/active.json"}):
            with self.subTest(state):
                self.assertEqual(self.stage(**state), (True, ""))
                self.assertFalse(getattr(self.launcher, "deploy_warnings", None))
        self.assertEqual(self.snapshot(), before)

    def test_a_proxy_file_the_proxy_refuses_stops_the_start(self):
        ok, why = self.stage(proxy="fail")
        self.assertFalse(ok)
        self.assertIn("What runs now was left as it is", why)
        self.assertIn("caddy rejects it. Fix it.", why)

    def test_a_proxy_file_docker_could_not_judge_is_a_warning(self):
        with patch.object(DockerComposeLauncher, "run_command", return_value=(False, "", "Command timed out after 60 seconds")):
            launcher = DockerComposeLauncher()
            launcher.stack_gate_finding = launcher.composer_floor_finding = lambda: ""
            launcher.resolve_secrets = lambda: (True, "")
            launcher.compose_config_json = lambda: {"services": {"caddy": {"image": "caddy:2", "volumes": [
                {"type": "bind", "source": str(self.root / ".proxy" / "Caddyfile"), "target": "/etc/caddy/Caddyfile"}]}}}
            stops, warnings = launcher.certain_failures()
        self.assertEqual(stops, [])
        self.assertIn("the file itself was not judged: Command timed out", " ".join(warnings))

    def test_another_warning_about_the_proxy_file_stays_with_check(self):
        self.assertEqual(self.stage(proxy="warn"), (True, ""))
        self.assertFalse(getattr(self.launcher, "deploy_warnings", None))

    def test_an_image_that_needs_a_newer_composer_stops_it(self):
        ok, why = self.stage(requires={"version": "1.30.0", "stack_schema": ">=5", "composer": ">=99.0.0"})
        self.assertFalse(ok)
        self.assertIn("requires Composer >=99.0.0", why)

    def test_files_older_than_the_image_can_run_on(self):
        needs_7 = {"version": "1.30.0", "stack_schema": ">=7", "composer": ">=1.0.0"}
        ok, why = self.stage(requires=needs_7)
        self.assertFalse(ok)
        self.assertIn("needs stack schema 7", why)

    def test_the_way_out_of_a_stack_below_schema_4_stays_open(self):
        (self.root / ".proxy" / "Caddyfile").write_text(
            ":80 {\n\troute {\n\t\thandle_path /media/* {\n\t\t\troot * /app/media\n\t\t\tfile_server\n\t\t}\n"
            "\t\treverse_proxy web:8000\n\t}\n}\n", encoding="utf-8")
        self.stamp(3, celery=True)
        self.assertEqual(self.stage(dlux=(1, 15, 1)), (True, ""))
        self.assertIn("needs stack schema 5", " ".join(self.launcher.deploy_warnings))

    def test_the_label_alone_never_stops_a_stack_djangolux_runs_on(self):
        # A proxy file Composer does not know keeps the stack at schema 5.
        path = self.root / ".proxy" / "default.conf.template"
        path.write_text(NGINX.replace("location / {", "location @app {"), encoding="utf-8")
        self.assertEqual(self.stage(label="6"), (True, ""))
        self.assertEqual(read_stamps((self.root / "compose.yml").read_text(encoding="utf-8")), [5])

    def test_report_and_force_say_it_and_go_on(self):
        before = self.snapshot()
        for state in ({"mode": "report"}, {"force": True}):
            with self.subTest(state):
                self.assertEqual(self.stage(proxy="fail", **state), (True, ""))
                self.assertIn("caddy rejects it", " ".join(self.launcher.deploy_warnings))
        self.assertEqual(self.snapshot(), before)

    def test_report_names_the_repairs_a_start_would_make(self):
        before = self.snapshot()
        self.assertEqual(self.stage(mode="report"), (True, ""))
        self.assertEqual(self.snapshot(), before)
        warned = " ".join(getattr(self.launcher, "deploy_warnings", None) or [])
        self.assertIn("Not up to date: downloads sent by the proxy", warned)
        self.assertIn("while COMPOSER_PRE_CHECK is report", warned)
        for state in ({"up_service": "caddy"}, {"environment": {"COMPOSER_IN_EXECUTOR": "1"}}):
            with self.subTest(state):
                self.assertEqual(self.stage(mode="report", **state), (True, ""))
                self.assertFalse(getattr(self.launcher, "deploy_warnings", None))

    def test_a_plain_start_never_restarts_the_database(self):
        before = self.snapshot()
        self.assertEqual(self.stage(restarts_database=True), (True, ""))
        self.assertEqual(self.snapshot(), before)
        self.assertIn("would restart the database: downloads sent by the proxy", " ".join(self.launcher.deploy_warnings))
        # A repair left for later is no reason to refuse the image that runs now.
        needs_7 = {"version": "1.30.0", "stack_schema": ">=7", "composer": ">=1.0.0"}
        self.assertEqual(self.stage(restarts_database=True, requires=needs_7), (True, ""))

    def test_the_relay_s_settings_wait_too_where_the_database_shares_their_block(self):
        for shared, applied in ((True, 0), (False, 1)):
            with self.subTest(shared), \
                    patch("composer.relay_env.inspect", return_value={"files": ["compose.yml"]}), \
                    patch("composer.relay_env.migrate", return_value={"applied": True, "files": ["compose.yml"]}) as migrate:
                self.assertEqual(
                    self.stage(restarts_database=False, shared_block_restarts_database=lambda: shared), (True, ""))
                self.assertEqual(migrate.call_count, applied)
                said = " ".join(getattr(self.launcher, "deploy_warnings", None) or [])
                self.assertEqual("would restart the database: the mail relay's settings" in said, shared)
                _code, text = self.command(shared_block_restarts_database=lambda: shared)
                self.assertEqual("because it would restart the database: the mail relay's settings" in text, shared)

    def test_off_does_nothing(self):
        before = self.snapshot()
        self.assertEqual(self.stage(mode="off", proxy="fail"), (True, ""))
        self.assertEqual(self.snapshot(), before)

    def test_a_start_of_named_services_repairs_nothing(self):
        before = self.snapshot()
        self.assertEqual(self.stage(up_service="caddy"), (True, ""))
        self.assertEqual(self.snapshot(), before)

    def test_a_repair_that_fails_is_said_and_does_not_stop_the_start(self):
        with patch("composer.send_files.migrate", side_effect=OSError("read-only")):
            self.assertEqual(self.stage(), (True, ""))
        self.assertIn("read-only", " ".join(self.launcher.deploy_warnings))

    def command(self, **state):
        self.stage(mode="off")  # prepares self.launcher
        launcher = self.launcher
        for name, value in state.items():
            setattr(launcher, name, value)

        @contextlib.contextmanager
        def environment():
            yield True, ""

        launcher._deployment_environment = environment
        launcher.resolve_active_compose_files = lambda: None
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = launcher.handle_pre_check([])
        return code, out.getvalue() + err.getvalue()

    def test_the_command_changes_nothing_and_says_what_a_start_does(self):
        before = self.snapshot()
        code, text = self.command()
        self.assertEqual((code, self.snapshot()), (0, before))
        self.assertIn("The start brings these up to date first: downloads sent by the proxy", text)
        code, text = self.command(_check_proxy_config=lambda: {"level": "fail", "message": "caddy rejects it.", "fix": ""})
        self.assertEqual(code, 2)
        self.assertIn("A start would be refused", text)

    def test_the_command_follows_the_start_s_mode(self):
        fails = {"_check_proxy_config": lambda: {"level": "fail", "message": "caddy rejects it.", "fix": ""}}
        for mode in ("report", "off"):
            with self.subTest(mode), patch.dict(os.environ, {"COMPOSER_PRE_CHECK": mode}):
                code, text = self.command()
                self.assertEqual(code, 0)
                self.assertNotIn("The start brings", text)
                self.assertIn(f"while COMPOSER_PRE_CHECK is {mode}", text)
                code, text = self.command(**fails)
                self.assertEqual(code, 0)
                self.assertIn("go ahead and fail", text)
        with patch.dict(os.environ, {"COMPOSER_PRE_CHECK": "yes"}):
            code, text = self.command()
        self.assertEqual(code, 2)
        self.assertIn("nothing was deployed", text)

    def test_a_wrong_option_is_not_a_refusal(self):
        launcher = DockerComposeLauncher()
        with contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit) as caught:
            launcher.handle_pre_check(["--nonsense"])
        self.assertEqual(caught.exception.code, 64)
        with contextlib.redirect_stdout(io.StringIO()) as out:
            self.assertEqual(launcher.handle_pre_check(["-d"]), 0)
        self.assertIn("not checked", out.getvalue())


class ComplaintTests(unittest.TestCase):
    def test_caddy_s_json_is_read_and_its_warnings_dropped(self):
        from composer.checkup import _proxy_complaint

        said = ('{"level":"warn","ts":1,"msg":"No files matching import glob pattern","pattern":"sites/*.caddy"}\n'
                '{"level":"error","ts":2,"msg":"adapting config using caddyfile: /etc/caddy/Caddyfile:85: unrecognized directive: encoode"}\n')
        self.assertEqual(_proxy_complaint(said),
                         "adapting config using caddyfile: /etc/caddy/Caddyfile:85: unrecognized directive: encoode.")
        self.assertEqual(_proxy_complaint("nginx: [emerg] unknown directive\nnginx: configuration file test failed\n"),
                         "nginx: [emerg] unknown directive nginx: configuration file test failed.")
        self.assertTrue(_proxy_complaint('{"level":"warn","msg":"only this"}').endswith("."))


class DatabaseTests(unittest.TestCase):
    """Does a new stamp recreate Postgres? Only where it shares the app's block, runs, and would stay as it is."""

    def judge(self, environment, *, containers="c1\n", wanted="db abc\n", runs="abc\n", block=None, started=""):
        launcher = DockerComposeLauncher()
        launcher.guard_started_db = started
        launcher.compose_config_json = lambda: {"services": {"db": {"environment": environment}}, "x-environment": block}
        launcher.run_docker_compose = lambda args, timeout=None: (True, containers if args[0] == "ps" else wanted, "")
        launcher.run_command = lambda command, timeout=None: (True, runs, "")
        return launcher.restamp_restarts_database() if block is None else launcher.shared_block_restarts_database()

    def test_the_cases(self):
        shared = {"DLUX_STACK_SCHEMA": "5"}
        self.assertFalse(self.judge({"POSTGRES_DB": "x"}))
        self.assertTrue(self.judge(shared))
        self.assertFalse(self.judge(shared, containers=""), "nothing runs yet")
        self.assertFalse(self.judge(shared, wanted="db def\n"), "this start recreates it anyway")
        self.assertTrue(self.judge(shared, wanted=""), "unreadable counts as yes")

    def test_a_database_this_run_started_to_read_it_serves_nobody_yet(self):
        block = {"POSTGRES_DB": "x"}
        self.assertFalse(self.judge({"DLUX_STACK_SCHEMA": "5"}, started="db"))
        self.assertFalse(self.judge(dict(block), block=block, started="db"))
        self.assertTrue(self.judge({"DLUX_STACK_SCHEMA": "5"}, started="other"))

    def test_a_line_in_the_shared_block_reaches_a_database_that_merges_it_stamped_or_not(self):
        block = {"POSTGRES_DB": "x", "DEFAULT_FROM_EMAIL": ""}
        self.assertTrue(self.judge(dict(block), block=block))
        self.assertTrue(self.judge({**block, "PGDATA": "/x"}, block=block))
        self.assertFalse(self.judge({"POSTGRES_DB": "x"}, block=block), "the database has its own lines")
        self.assertFalse(self.judge(dict(block), block=block, containers=""), "nothing runs yet")
        self.assertFalse(self.judge(dict(block), block=block, wanted="db def\n"), "this start recreates it anyway")


if __name__ == "__main__":
    unittest.main()
