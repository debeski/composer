"""Stacks from before DjangoLux 1.16, brought up to date late (upgrade test 1.12 to 1.20, 2026-12-26).

They run celery and no worker and carry no schema stamp. Their Updates card took an image from 1.16 on, and
nothing was left to finish the update: the site stayed closed. The card also showed a green tick while newer
releases were out, and `check` said nothing about either.
"""

import json
import os
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from composer import guidance, old_dlux
from composer.checkup import FAIL, OK, WARN
from composer.dlux_package_cli import build_availability_payload
from composer.downgrade_guard import RUNTIME_STATE_SCRIPT
from composer.launcher import DockerComposeLauncher
from composer.stack_cleanup import StackCleanupError

CELERY_ONLY = "services:\n  web:\n    image: shop\n  celery:\n    image: shop\n    command: celery -A config worker\n"
WITH_WORKER = CELERY_ONLY + "  worker:\n    image: shop\n    command: python manage.py dlux_worker\n"


class _Stack(unittest.TestCase):
    def setUp(self):
        holder = tempfile.TemporaryDirectory()
        self.addCleanup(holder.cleanup)
        self.root = Path(holder.name).resolve()
        self.addCleanup(os.chdir, os.getcwd())
        os.chdir(self.root)
        self.launcher = DockerComposeLauncher()
        self.files(CELERY_ONLY)

    def files(self, compose, **others):
        (self.root / "compose.yml").write_text(compose, encoding="utf-8")
        for name, text in others.items():
            (self.root / name.replace("_", ".")).write_text(text, encoding="utf-8")
        self.launcher.active_compose_files = ["compose.yml"]
        self.launcher.services = [line.strip(" :") for line in compose.splitlines() if line.startswith("  ") and line[2] != " "]


class CardImageUpdateTests(_Stack):
    """F1: the gate skipped a stack without a stamp, whatever else its files say."""

    def finding(self, needs=5):
        with patch.object(self.launcher, "compose_config_images", return_value=["shop:latest"]), \
                patch.object(self.launcher, "image_stack_schema", return_value=needs):
            return self.launcher.stack_gate_finding()

    def test_an_image_that_needs_worker_is_refused_with_the_way_up(self):
        said = self.finding()
        self.assertIn("celery and no worker", said)
        for command in ("./start.sh self update", "./start.sh update", "./start.sh check --fix"):
            self.assertIn(command, said)
        self.assertNotIn("once the project has an image", said, "it is at hand")

    def test_the_card_is_refused_and_a_start_on_the_server_only_warned(self):
        for resident in (True, False):
            with self.subTest(resident=resident), patch.object(self.launcher, "stack_gate_finding", return_value="Stack gate: x"), \
                    patch.object(self.launcher, "composer_floor_finding", return_value=""), \
                    patch.object(self.launcher, "gate_enabled", return_value=resident):
                self.launcher.gate_stack_schema = {"deployed": 0, "required": 5}
                allowed, said = self.launcher.preflight_stack_gate()
                self.assertEqual(allowed, not resident)
                self.assertNotIn("--force", said)
                stops, warnings = self.launcher.certain_failures()
                self.assertEqual((stops, warnings), ([], ["Stack gate: x"]))

    def test_nothing_is_said_where_the_layout_is_not_known(self):
        self.assertEqual(self.finding(needs=4), "")
        self.assertEqual(self.finding(needs=None), "")
        self.files(WITH_WORKER)
        self.assertEqual(self.finding(), "")
        self.files("services:\n  web:\n    image: shop\n")
        self.assertEqual(self.finding(), "", "neither service: unknown, as before")

    def test_a_stamped_stack_keeps_its_own_words(self):
        self.files('x-environment: &env\n  DLUX_STACK_SCHEMA: "4"\n' + CELERY_ONLY)
        self.assertIn("stack files are schema 4", self.finding())


class WayUpTests(_Stack):
    def test_the_words_the_projects_own_wrapper_knows(self):
        self.assertEqual(old_dlux.self_update("."), "./start.sh self update")
        for marker, command in (("3", "self update"), ("4", "self update"), ("5", "update self"), ("10", "update self")):
            self.files(CELERY_ONLY, start_sh=f"#!/bin/bash\n# composer-wrapper: {marker}\n")
            self.assertEqual(old_dlux.self_update("."), f"./start.sh {command}")

    def test_a_repository_is_told_to_change_its_own_files(self):
        (self.root / ".composer-files").write_text("repository\n")
        self.assertIn("into the repository", old_dlux.way_up("."))
        self.assertNotIn("./start.sh update", old_dlux.card_text("1.12.0", "1.20.2"))


class CardTextTests(_Stack):
    """F4: DjangoLux 1.12 keeps ``reason`` to itself and prints ``error``."""

    def payload(self, running="1.12.0", inline=False, source="image", baked="1.12.0"):
        runtime = SimpleNamespace(
            state_dir=self.root, exists=lambda: True, quarantined_versions=lambda: [], quarantined_reason=lambda version: None,
            read_active=lambda: {"version": running, "source": source},
        )
        described = {"version": "1.20.2", "inline_safe": inline, "reason": "" if inline else "It needs stack schema 5.", "manifest": {}}
        with patch("composer.dlux_release_source.describe", return_value=described), \
                patch("composer.dlux_package_cli.availability.stack_schema_way_out", return_value=""):
            return build_availability_payload(channel="stable", runtime=runtime, baked=lambda: baked)

    def test_an_old_card_is_told_in_the_field_it_shows(self):
        payload = self.payload()
        self.assertIn("DjangoLux 1.12.0 is far behind: 1.20.2 is out", payload["error"])
        self.assertIn("./start.sh check --fix", payload["error"])
        self.assertEqual((payload["version"], payload["reason"]), ("1.20.2", "It needs stack schema 5."))
        self.assertLess(len(payload["error"]), 400)

    def test_others_are_not(self):
        self.assertEqual(self.payload(running="1.16.0", baked="1.16.0")["error"], "")
        self.assertEqual(self.payload(inline=True)["error"], "")
        self.assertEqual(self.payload(running="1.20.2", baked="1.20.2")["error"], "")
        self.assertEqual(self.payload(running="", baked="")["error"], "", "an unknown DjangoLux is not an old one")

    def test_the_image_that_runs_counts_before_what_was_recorded(self):
        # A refused update, or a pull, leaves the new image under the tag while the old one runs on.
        self.assertIn("1.12.0 is far behind", self.payload(running="1.12.0", baked="1.20.0")["error"])
        self.files(WITH_WORKER)
        self.assertEqual(self.payload(running="1.12.0", baked="1.20.0")["error"], "", "worker is there: the image counts")
        self.files(CELERY_ONLY)
        self.assertIn("1.15.5 is far behind", self.payload(running="1.15.5", source="volume", baked="1.12.0")["error"])


class SiteClosedTests(_Stack):
    """F3: the flag was up and no update ran; `check` said nothing."""

    def check(self, state, on_new=True):
        with patch.object(self.launcher, "_volume_state", return_value={"update": state}), \
                patch.object(self.launcher, "_stack_on_dlux", return_value=on_new):
            return self.launcher._check_site_closed()

    def test_a_flag_nobody_lowers_fails_and_says_what_to_run(self):
        found = self.check({"flag": 7300, "quiet": 7000})
        self.assertEqual(found["level"], FAIL)
        self.assertIn("for 2 hours now", found["message"])
        self.assertIn("check --fix", found["fix"])
        self.files(WITH_WORKER)
        found = self.check({"flag": 900, "quiet": 800})
        self.assertIn("./start.sh restart worker", found["fix"])

    def test_an_update_that_runs_or_waits_is_no_fault(self):
        self.assertIsNone(self.check({}))
        for state in ({"flag": 900, "quiet": 4}, {"flag": 900, "quiet": 900, "waiting": 900}):
            self.assertEqual(self.check(state)["level"], OK, state)
        self.assertEqual(self.check({"flag": 4000, "quiet": 4000, "waiting": 4000})["level"], FAIL)

    def script(self, files, ages):
        state = self.root / "volume" / "state"
        state.mkdir(parents=True, exist_ok=True)
        for name, value in files.items():
            (state / name).write_text(json.dumps(value))
            at = time.time() - ages.get(name, 0)
            os.utime(state / name, (at, at))
        out = subprocess.run([sys.executable, "-c", RUNTIME_STATE_SCRIPT, str(self.root / "volume")], capture_output=True, text=True, check=True)
        return json.loads(out.stdout).get("update")

    def test_what_the_volume_says(self):
        self.assertIsNone(self.script({}, {}))
        said = self.script({"maintenance": {"token": "a"}, "image-update-request.json": {"token": "a"}}, {"maintenance": 500, "image-update-request.json": 500})
        self.assertTrue(499 <= said["flag"] <= 510 and 499 <= said["waiting"] <= 510)
        said = self.script({"maintenance": {"token": "a"}, "image-update-request.json": {"token": "a"},
                            "image-update-request.json.ack": {"token": "a"}}, {"maintenance": -7200, "image-update-request.json.ack": -7100})
        self.assertEqual(said, {"flag": -1}, "the clock was set back")
        found = self.check(said)
        self.assertEqual(found["level"], FAIL)
        self.assertIn("gets the maintenance page, and no update", found["message"])
        (self.root / "volume" / "state" / "maintenance").unlink()
        said = self.script({"image-update-request.json.ack": {"token": "a", "exit_code": 1}, "package-available.json": {"version": "1.20.2"}},
                           {"image-update-request.json.ack": 400})
        self.assertNotIn("waiting", said)
        self.assertTrue(399 <= said["quiet"] <= 410)
        self.assertEqual(said["newest"], "1.20.2")


class OldDluxFindingTests(_Stack):
    """F5: DjangoLux 1.12 was no news to `check`."""

    def check(self, running, newest="1.20.2"):
        with patch.object(self.launcher, "_running_dlux_version", return_value=running), \
                patch.object(self.launcher, "_volume_state", return_value={"update": {"newest": newest}}):
            return self.launcher._check_old_dlux()

    def test_it_is_named_with_the_newest_release_and_the_way_up(self):
        found = self.check((1, 12, 0))
        self.assertEqual((found["level"], found["name"]), (WARN, "dlux-age"))
        self.assertIn("DjangoLux 1.12.0", found["message"])
        self.assertIn("newest release is 1.20.2", found["message"])
        self.assertIn("./start.sh update", found["fix"])
        self.assertNotIn("newest", self.check((1, 12, 0), newest="")["message"])

    def test_a_current_one_or_an_unknown_one_is_not(self):
        self.assertIsNone(self.check((1, 16, 0)))
        self.assertIsNone(self.check(None))

    def test_the_end_of_a_start_says_it(self):
        self.launcher.app_image_target = lambda: ("shop", ["web"])
        for version, compose, said in (("1.12.0", CELERY_ONLY, 1), ("1.16.0", CELERY_ONLY, 0), ("1.12.0", WITH_WORKER, 0)):
            self.files(compose)
            self.launcher.deploy_warnings = []
            with patch.object(self.launcher, "image_requirements", return_value={"version": version}):
                self.launcher.warn_old_dlux()
            self.assertEqual(len(self.launcher.deploy_warnings), said, (version, compose))


class OneWayUpTests(_Stack):
    def test_stored_files_name_the_same_steps_as_the_age(self):
        from composer.dlux_upgrade_path import Stone

        with patch.object(self.launcher, "_running_dlux_version", return_value=(1, 12, 0)), \
                patch.object(self.launcher, "_baked_dlux_release", return_value="1.12.0"), \
                patch("composer.dlux_upgrade_path.find_stone", return_value=Stone(None)):
            self.assertIn(old_dlux.way_up("."), self.launcher._stored_files_way_out())
            self.launcher._stored_files_way_out_cache = None
            self.files(WITH_WORKER)
            self.assertIn("'./start.sh pull'", self.launcher._stored_files_way_out())


class LeftOverCeleryTests(_Stack):
    """The start that adds worker ended as failed, because celery stayed and its new image has none."""

    def leave_out(self, missing=True, reason="The project image has no Celery.", scope=None, needs=(), **settings):
        self.files(WITH_WORKER + ("  beat:\n    image: shop\n" if needs else ""))
        self.launcher.deploy_warnings, self.launcher.exclude_services = [], []
        self.launcher.up_service, self.launcher._celery_missing = scope, missing
        for name in ("dev_mode", "build_images"):
            setattr(self.launcher, name, settings.get(name, False))
        model = {"services": {"beat": {"depends_on": {name: {} for name in needs}}, "web": {}}}
        with patch.object(self.launcher, "_celery_unusable", return_value=reason), \
                patch.object(self.launcher, "compose_config_json", return_value=model), \
                patch.object(self.launcher, "run_docker_compose", return_value=(True, "", "")) as compose:
            held = self.launcher.leave_out_celery_without_celery()
        return held, compose

    def test_a_celery_that_cannot_run_is_left_out_and_stopped(self):
        held, compose = self.leave_out()
        self.assertEqual(held, ["celery"])
        self.assertEqual(compose.call_args.args[0], ["stop", "celery"])
        self.assertEqual(self.launcher.services, ["web", "worker"])
        self.assertIn("check --fix", self.launcher.deploy_warnings[0])
        self.assertEqual(self.leave_out(scope=["web", "celery"])[0], ["celery"])
        self.assertEqual(self.launcher.up_service, ["web"], "or `up` would start it again, unwatched")

    def test_it_stays_where_that_is_not_certain_or_somebody_needs_it(self):
        for said, case in (
            ("it works", {"reason": "", "missing": False}),
            ("an app the bare image does not show", {"reason": "The project image has no Celery app 'shop'.", "missing": False}),
            ("asked for by name", {"scope": ["celery"]}), ("not asked for", {"scope": ["web"]}),
            ("another service needs it", {"needs": ("celery",)}),
            ("the image is still to be built", {"build_images": True}), ("development", {"dev_mode": True}),
        ):
            held, compose = self.leave_out(**case)
            self.assertEqual((held, compose.called), ([], False), said)
        self.files(CELERY_ONLY)
        with patch.object(self.launcher, "_celery_unusable", side_effect=AssertionError("asked")):
            self.assertEqual(self.launcher.leave_out_celery_without_celery(), [])


class WorkerBeforeTheNewImageTests(_Stack):
    """A stack whose database shares the app's block kept waiting for worker, and the new image started without it."""

    def test_worker_is_not_held_back_for_a_database_restart_when_the_image_needs_it(self):
        with patch.object(self.launcher, "restamp_restarts_database", return_value=True):
            for finding, held in (("Stack gate: x", False), ("", True)):
                with patch.object(self.launcher, "stack_gate_finding", return_value=finding):
                    self.assertEqual(self.launcher._restarts_database("needs_worker", {}), held)
                    self.assertTrue(self.launcher._restarts_database("send_files", {}))


class FailedDeployTextTests(_Stack):
    def test_who_sees_the_maintenance_page(self):
        with patch.object(self.launcher, "edge_proxy_services", return_value=["caddy"]), \
                patch.object(self.launcher, "ensure_edge_proxy", return_value=([], "")):
            for up, said in ((True, "every visitor gets the maintenance page until DjangoLux closes the update"),
                             (False, "whenever web cannot answer")):
                with patch.object(self.launcher, "maintenance_flag_up", return_value=up):
                    self.assertIn(said, self.launcher.keep_site_reachable("x"))


class OneRunTests(_Stack):
    """F6: the maintenance page took a second run, because the pair that publishes it is updated last."""

    def test_an_old_agent_does_not_keep_the_page_waiting(self):
        self.launcher.runtime_volume = lambda: "shop_dlux_runtime"
        self.launcher.run_command = Mock(return_value=(True, "", ""))
        plan = {"maintenance_legacy": True, "maintenance_unpublished": False}
        for version, own in (("1.6.0", True), ("1.13.3", False)):
            fixes, done = [], {"files": ["compose.yml"], "override": "", "backup_root": "x"}
            with patch.object(self.launcher, "_agent_running", return_value=True), \
                    patch.object(self.launcher, "_resident_agent_version", return_value=version), \
                    patch("composer.checkup.proxy_repairs.maintenance_migration.migrate", return_value=done) as migrate:
                self.launcher._apply_maintenance_page(plan, fixes)
            self.assertEqual([entry["level"] for entry in fixes], [OK], version)
            self.assertEqual(migrate.call_args.kwargs["publisher"] is not None, own)

    def test_the_page_is_published_on_the_volume_by_this_composer(self):
        self.launcher.runtime_volume = lambda: "shop_dlux_runtime"
        self.launcher.run_command = Mock(return_value=(True, "composer:x", ""))
        self.assertFalse(self.launcher._publish_page())
        argv = self.launcher.run_command.call_args.args[0]
        self.assertIn("shop_dlux_runtime:/opt/dlux-runtime", argv)
        self.assertEqual(argv[-3:], ["composer:x", "maintenance", "publish"])
        (self.root / ".proxy" / "maintenance").mkdir(parents=True)
        (self.root / ".proxy" / "maintenance" / "index.html").write_text("x")
        self.assertTrue(self.launcher._publish_page())
        self.assertIn(f"{self.root}/.proxy/maintenance:/project-page:ro", self.launcher.run_command.call_args.args[0])

    def test_a_linked_page_is_refused_as_the_agent_refuses_it(self):
        self.launcher.runtime_volume = lambda: "shop_dlux_runtime"
        self.launcher.run_command = Mock(return_value=(True, "composer:x", ""))
        (self.root / "page").mkdir()
        (self.root / "page" / "index.html").write_text("x")
        (self.root / ".proxy").mkdir()
        (self.root / ".proxy" / "maintenance").symlink_to("../page")
        with self.assertRaises(StackCleanupError):
            self.launcher._publish_page()


class NextStepTests(unittest.TestCase):
    """F6: "Still needs you" led in a circle, or said two things about one repair."""

    def test_a_service_without_a_container_is_started_not_read(self):
        found = {"name": "services", "message": "worker has no container, so nothing runs."}
        self.assertEqual(guidance.next_command(found), "./start.sh")
        self.assertEqual(guidance.next_command({**found, "message": "web is unhealthy; worker has no container, so x."}), "./start.sh logs web")

    def test_a_mention_of_the_repair_is_not_advice_to_run_it(self):
        text = "Not recreated, so that check --fix does not deploy another image on the side: web. Run './start.sh' to deploy it on purpose."
        self.assertEqual(guidance.next_command({"name": "fix:recreate", "message": text}), "./start.sh")

    def test_a_repair_that_failed_speaks_for_its_finding(self):
        finding = {"level": WARN, "name": "maintenance-page", "message": "x", "fix": "Run './start.sh check --fix' to move it."}
        failed = {"level": FAIL, "name": "fix:maintenance-page", "message": "Run './start.sh agent update', then './start.sh check --fix' again."}
        self.assertEqual(guidance.summary([finding], [failed], [])["still"], [("fix:maintenance-page", "./start.sh agent update")])

    def test_a_repair_that_failed_and_names_no_step_leaves_the_word_to_its_finding(self):
        finding = {"level": WARN, "name": "redis-persistence", "message": "x", "fix": "Run './start.sh check --fix'.",
                   "manual": "edit redis's command by hand"}
        failed = {"level": FAIL, "name": "fix:redis-persistence", "message": "A variable holds several words."}
        self.assertEqual(guidance.summary([finding], [failed], [])["still"], [("redis-persistence", "edit redis's command by hand")])

    def test_the_repair_counts_as_advice_without_quotes_too(self):
        found = {"name": "app-permissions", "message": "x", "fix": "./start.sh check --fix adds the group bits the app needs"}
        self.assertEqual(guidance.next_command(found), "./start.sh check --fix")


if __name__ == "__main__":
    unittest.main()
