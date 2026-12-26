"""`check --fix` drops the old `admin` default from `ADMIN_PASS`, as DjangoLux's scaffold passes it."""

import json
import os
import shutil
import unittest
from functools import partial
from pathlib import Path
from unittest.mock import patch

from composer import admin_pass_env
from composer import worker_migration as wm
from composer.checkup import OK, WARN
from tests import compose_model
from tests.test_check_round2 import _FixRun, _in, _Project

FIXTURES = Path(__file__).resolve().parent / "fixtures"
SCHEMA_4 = FIXTURES / "schema-4"
SCHEMA_4_COMPOSE = (SCHEMA_4 / "compose.yml").read_text(encoding="utf-8")
DLUX_PROJECT = (
    Path(__file__).resolve().parents[3] / "pkg-django-lux" / "main" / "dlux" / "scaffold" / "templates" / "project"
)
SECRET = "Long-enough-1"


class _Clean(_Project):
    def setUp(self):
        super().setUp()
        env = patch.dict(os.environ, {}, clear=False)
        env.start()
        self.addCleanup(env.stop)
        os.environ.pop("ADMIN_PASS", None)


class TransformTests(unittest.TestCase):
    def test_every_generated_form_loses_the_default(self):
        for before, after in (
            ("      ADMIN_PASS: ${ADMIN_PASS:-admin}\n", "      ADMIN_PASS: ${ADMIN_PASS:-}\n"),
            ('      ADMIN_PASS: "${ADMIN_PASS:-admin}"  # first admin\n', '      ADMIN_PASS: "${ADMIN_PASS:-}"  # first admin\n'),
            ("      - ADMIN_PASS=${ADMIN_PASS:-admin}\n", "      - ADMIN_PASS=${ADMIN_PASS:-}\n"),
            ("  ADMIN_PASS: ${ADMIN_PASS-admin}\n", "  ADMIN_PASS: ${ADMIN_PASS:-}\n"),
        ):
            with self.subTest(before=before):
                self.assertEqual(admin_pass_env.transform(before), after)
                self.assertEqual(admin_pass_env.transform(after), after)

    def test_anything_else_is_left_alone(self):
        for text in (
            "      ADMIN_PASS: ${ADMIN_PASS:-admin2}\n",
            "      ADMIN_PASS: ${ADMIN_PASS:-}\n",
            "      ADMIN_PASS: ${ADMIN_PASS}\n",
            "      OTHER: ${ADMIN_PASS:-admin}\n",
            "      # ADMIN_PASS: ${ADMIN_PASS:-admin}\n",
        ):
            with self.subTest(text=text):
                self.assertEqual(admin_pass_env.transform(text), text)

    def test_the_carriers_are_named_in_file_order(self):
        self.assertEqual(admin_pass_env.carriers(SCHEMA_4_COMPOSE), ["web", "celery"])
        self.assertEqual(admin_pass_env.carriers(wm.migrate_compose(SCHEMA_4_COMPOSE)), ["web", "worker", "celery"])
        self.assertEqual(admin_pass_env.carriers(admin_pass_env.transform(SCHEMA_4_COMPOSE)), [])
        shared = "x-environment: &env\n  ADMIN_PASS: ${ADMIN_PASS:-admin}\nservices:\n  web:\n    environment:\n      <<: *env\n"
        self.assertEqual(admin_pass_env.carriers(shared), [admin_pass_env.SHARED_BLOCK])

    def test_only_the_default_changes(self):
        fixed = admin_pass_env.transform(SCHEMA_4_COMPOSE)
        self.assertEqual(fixed.replace("${ADMIN_PASS:-}", "${ADMIN_PASS:-admin}"), SCHEMA_4_COMPOSE)

    def test_the_scaffold_has_nothing_to_drop(self):
        template = DLUX_PROJECT / "compose.yml.tmpl"
        if not template.is_file() or "ADMIN_PASS:-admin" in template.read_text(encoding="utf-8"):
            self.skipTest("No DjangoLux checkout alongside whose scaffold passes ADMIN_PASS with no default")
        text = template.read_text(encoding="utf-8")
        self.assertIn(f"ADMIN_PASS: {admin_pass_env.VALUE}", text)
        self.assertEqual(admin_pass_env.transform(text), text)


class MigrateTests(_Clean):
    def test_the_original_is_archived_and_the_file_keeps_its_line_endings(self):
        self.write("compose.yml", SCHEMA_4_COMPOSE.replace("\n", "\r\n"))
        outcome = admin_pass_env.migrate(self.root, ["compose.yml"], command_runner=compose_model.docker)
        self.assertTrue(outcome["applied"])
        self.assertEqual(outcome["files"], ["compose.yml"])
        data = (self.root / "compose.yml").read_bytes()
        self.assertNotIn(b"ADMIN_PASS:-admin", data)
        self.assertEqual(data.count(b"ADMIN_PASS: ${ADMIN_PASS:-}\r\n"), 2)
        self.assertNotIn(b"\n", data.replace(b"\r\n", b""))
        archived = list(Path(outcome["backup_root"]).glob("admin-pass/compose.yml"))
        self.assertEqual(len(archived), 1)
        self.assertIn(b"${ADMIN_PASS:-admin}", archived[0].read_bytes())
        self.assertFalse(admin_pass_env.migrate(self.root, ["compose.yml"], command_runner=compose_model.docker)["applied"])

    def test_the_secrets_file_is_not_touched(self):
        self.write("compose.yml", SCHEMA_4_COMPOSE)
        secrets = self.write(".secrets/.env", f"ADMIN_PASS={SECRET}\n")
        before = secrets.stat()
        admin_pass_env.migrate(self.root, ["compose.yml"], command_runner=compose_model.docker)
        after = secrets.stat()
        self.assertEqual((before.st_mtime_ns, before.st_ino), (after.st_mtime_ns, after.st_ino))
        self.assertNotIn(SECRET, admin_pass_env.preview(self.root, ["compose.yml"])["diff"])


class CheckTests(_Clean):
    def test_a_stack_with_the_default_is_warned_and_a_current_one_says_nothing(self):
        self.write("compose.yml", SCHEMA_4_COMPOSE)
        self.write(".secrets/.env", f"ADMIN_PASS={SECRET}\n")
        with _in(self.root):
            result = self.launcher._check_admin_pass_default()
        self.assertEqual(result["level"], WARN)
        self.assertEqual(result["name"], "admin-pass-default")
        self.assertIn("compose.yml passes ADMIN_PASS to web and celery with the default 'admin'", result["message"])
        self.assertIn("check --fix", result["fix"])
        self.assertNotIn(SECRET, json.dumps(result))
        self.write("compose.yml", admin_pass_env.transform(SCHEMA_4_COMPOSE))
        with _in(self.root):
            self.assertIsNone(self.launcher._check_admin_pass_default())

    def test_a_shared_default_names_the_services_that_merge_it(self):
        self.write("compose.yml", "x-environment: &env\n  ADMIN_PASS: ${ADMIN_PASS:-admin}\n"
                                  "services:\n  web:\n    environment:\n      <<: *env\n")
        with _in(self.root):
            result = self.launcher._check_admin_pass_default()
        self.assertIn("passes ADMIN_PASS to every service that merges x-environment with the default", result["message"])

    def test_a_confirmed_fix_drops_the_warning_from_the_report(self):
        self.write("compose.yml", admin_pass_env.transform(SCHEMA_4_COMPOSE))
        self.launcher.services = []
        self.launcher._fix_confirmed = True
        results = [
            {"level": WARN, "name": "admin-pass-default", "message": "before"},
            {"level": OK, "name": "versions", "message": "kept"},
        ]
        with _in(self.root):
            self.launcher._recheck_after_fix(results)
        self.assertEqual([result["name"] for result in results], ["versions"])


class LifecycleTests(_Clean):
    SERVICES = ["web", "worker", "celery", "caddy"]

    def expected(self, secrets):
        self.write("compose.yml", wm.migrate_compose(SCHEMA_4_COMPOSE))
        self.write(".secrets/.env", secrets)
        self.launcher.services = list(self.SERVICES)
        plan = {"admin_pass_files": ["compose.yml"], "admin_pass_services": ["web", "worker", "celery"]}
        with _in(self.root):
            return self.launcher._lifecycle_expectation(plan)["recreate"]

    def test_the_carriers_change_only_when_the_secrets_leave_it_out(self):
        self.assertEqual(self.expected("ADMIN_PASS=\n"), ["celery", "web", "worker"])
        self.assertEqual(self.expected("DJANGO_SECRET_KEY=k\n"), ["celery", "web", "worker"])
        self.assertEqual(self.expected(f"ADMIN_PASS={SECRET}\n"), [])


class FixRunTests(_FixRun, _Clean):
    def test_the_fix_is_listed_applied_and_reported(self):
        shutil.copyfile(SCHEMA_4 / "compose.yml", self.root / "compose.yml")
        listed = []
        plan = self.plan(admin_pass_files=["compose.yml"], admin_pass_services=["web", "celery"])
        args = __import__("types").SimpleNamespace(yes=True, file="", dev=False, no_recreate=False)
        with _in(self.root), patch.object(self.launcher, "_fix_plan", return_value=plan), \
                patch("composer.confirmation.confirm", side_effect=lambda title, lines, **_k: listed.extend(lines) or True), \
                patch.object(admin_pass_env, "migrate", partial(admin_pass_env.migrate, command_runner=compose_model.docker)), \
                patch.object(self.launcher, "_container_states", return_value=[]):
            self.launcher._capture_lifecycle = False
            fixes = self.launcher._maybe_fix(args, [])
        self.assertTrue(any(line.startswith("Drop the default 'admin' from ADMIN_PASS (compose.yml)") for line in listed),
                        listed)
        entry = next(fix for fix in fixes if fix["name"] == "fix:admin-pass-default")
        self.assertEqual(entry["level"], OK, entry)
        self.assertNotIn("ADMIN_PASS:-admin", (self.root / "compose.yml").read_text(encoding="utf-8"))


if __name__ == "__main__":
    unittest.main()
