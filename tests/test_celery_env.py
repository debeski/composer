"""R2-019 follow-up: `CELERY_*` keys a stack keeps once no service runs Celery."""

import shutil
import types
import unittest
from functools import partial
from pathlib import Path
from unittest.mock import patch

from composer import celery_env
from composer import worker_migration as wm
from composer.agent_installer import _service_block_span
from composer.checkup import OK, WARN
from tests import compose_model
from tests.test_check_round2 import _FixRun, _in, _Project

FIXTURES = Path(__file__).resolve().parent / "fixtures"
SCHEMA_4_COMPOSE = (FIXTURES / "schema-4" / "compose.yml").read_text(encoding="utf-8")
DLUX_PROJECT = (
    Path(__file__).resolve().parents[3] / "pkg-django-lux" / "main" / "dlux" / "scaffold" / "templates" / "project"
)


def _without(text, service):
    span = _service_block_span(text, service)
    return text[:span[0]] + text[span[1]:]


# Schema 5 without celery: the walked stack's shape. db still merges x-environment there.
WALKED = _without(wm.migrate_compose(SCHEMA_4_COMPOSE), "celery")
# The same with db on its own environment, as the current scaffold has it.
WALKED_DB_APART = WALKED.replace("    environment:\n      <<: *de\n      POSTGRES_USER", "    environment:\n"
                                 "      POSTGRES_USER", 1)

SMALL = (
    "x-environment: &de\n  REDIS_URL_DB: \"redis://redis:6379/1\"\n"
    "  CELERY_BROKER_URL: \"redis://redis:6379/2\"\n  CELERY_RESULT_BACKEND: 'redis://redis:6379/3'  # results\n"
    "services:\n  web:\n    image: x\n    environment:\n      <<: *de\n"
    "      - CELERY_TASK_ALWAYS_EAGER=True\n  worker:\n    image: x\n    environment:\n      <<: *de\n"
)


class LeftoverTests(unittest.TestCase):
    def test_nothing_is_a_leftover_while_a_service_runs_celery(self):
        self.assertTrue(celery_env.runs_celery([SCHEMA_4_COMPOSE]))
        self.assertTrue(celery_env.runs_celery([wm.migrate_compose(SCHEMA_4_COMPOSE)]))
        tasks = SMALL + "  tasks:\n    image: x\n    command: [\"celery\", \"-A\", \"shop\", \"worker\"]\n"
        self.assertTrue(celery_env.runs_celery([tasks]))
        self.assertEqual(celery_env.leftovers([tasks]), [[]])
        self.assertEqual(celery_env.transform([SCHEMA_4_COMPOSE]), [SCHEMA_4_COMPOSE])

    def test_a_comment_naming_celery_does_not_count(self):
        text = SMALL.replace("  worker:\n    image: x\n",
                             "  worker:\n    image: x\n    # was celery\n    command: [\"python\", \"manage.py\", "
                             "\"dlux_worker\"]  # replaces celery\n")
        self.assertFalse(celery_env.runs_celery([text]))

    def test_only_the_old_scaffold_values_in_an_app_only_block_are_removable(self):
        entries = {entry["key"]: entry for entry in celery_env.leftovers([SMALL])[0]}
        self.assertEqual(set(entries), {"CELERY_BROKER_URL", "CELERY_RESULT_BACKEND", "CELERY_TASK_ALWAYS_EAGER"})
        self.assertTrue(entries["CELERY_BROKER_URL"]["removable"])
        self.assertTrue(entries["CELERY_RESULT_BACKEND"]["removable"])
        self.assertEqual((entries["CELERY_TASK_ALWAYS_EAGER"]["owner"], entries["CELERY_TASK_ALWAYS_EAGER"]["reason"]),
                         ("web", "value"))
        fixed = celery_env.transform([SMALL])[0]
        self.assertNotIn("CELERY_BROKER_URL", fixed)
        self.assertNotIn("CELERY_RESULT_BACKEND", fixed)
        self.assertIn("      - CELERY_TASK_ALWAYS_EAGER=True\n", fixed)
        self.assertEqual(celery_env.transform([fixed]), [fixed])

    def test_a_block_db_merges_is_held(self):
        entries = celery_env.leftovers([WALKED])[0]
        self.assertEqual([(e["key"], e["reason"]) for e in entries],
                         [("CELERY_BROKER_URL", "shared"), ("CELERY_RESULT_BACKEND", "shared")])
        self.assertEqual(celery_env.transform([WALKED]), [WALKED])
        fixed = celery_env.transform([WALKED_DB_APART])[0]
        self.assertEqual(
            fixed,
            WALKED_DB_APART.replace('  CELERY_BROKER_URL: "redis://redis:6379/2"\n', "")
            .replace('  CELERY_RESULT_BACKEND: "redis://redis:6379/3"\n', ""),
        )

    def test_a_celery_service_in_another_file_keeps_the_keys(self):
        dev = "services:\n  celery:\n    build: .\n"
        self.assertEqual(celery_env.leftovers([WALKED_DB_APART, dev]), [[], []])

    def test_the_scaffold_has_no_leftovers(self):
        template = DLUX_PROJECT / "compose.yml.tmpl"
        if not template.is_file():
            self.skipTest("No DjangoLux checkout alongside")
        text = template.read_text(encoding="utf-8")
        self.assertEqual(celery_env.leftovers([text]), [[]])


class MigrateTests(_Project):
    def test_the_original_is_archived_and_the_file_keeps_its_line_endings(self):
        self.write("compose.yml", WALKED_DB_APART.replace("\n", "\r\n"))
        state = celery_env.inspect(self.root, ["compose.yml"])
        self.assertEqual(state["files"], ["compose.yml"])
        self.assertEqual(state["services"], ["x-environment"])
        self.assertEqual(state["held"], [])
        self.assertIn("-  CELERY_BROKER_URL", celery_env.preview(self.root, ["compose.yml"])["diff"])
        outcome = celery_env.migrate(self.root, ["compose.yml"], command_runner=compose_model.docker)
        self.assertTrue(outcome["applied"])
        data = (self.root / "compose.yml").read_bytes()
        self.assertNotIn(b"CELERY_", data)
        self.assertNotIn(b"\n", data.replace(b"\r\n", b""))
        archived = list(Path(outcome["backup_root"]).glob("celery-env/compose.yml"))
        self.assertEqual(len(archived), 1)
        self.assertIn(b"CELERY_BROKER_URL", archived[0].read_bytes())
        self.assertFalse(celery_env.migrate(self.root, ["compose.yml"], command_runner=compose_model.docker)["applied"])

    def test_a_read_only_file_stops_with_nothing_changed(self):
        path = self.write("compose.yml", WALKED_DB_APART)
        path.chmod(0o444)
        self.addCleanup(path.chmod, 0o644)
        with self.assertRaises(PermissionError):
            celery_env.migrate(self.root, ["compose.yml"], command_runner=compose_model.docker)
        self.assertEqual(path.read_text(encoding="utf-8"), WALKED_DB_APART)
        self.assertFalse((self.root / ".xclude").exists())


class LifecycleTests(_Project):
    def test_the_mergers_of_the_block_are_recreated(self):
        self.write("compose.yml", WALKED_DB_APART)
        self.launcher.services = ["db", "web", "worker", "smtp-relay", "caddy"]
        plan = {"celery_env_files": ["compose.yml"], "celery_env_services": ["x-environment"]}
        with _in(self.root), patch.object(self.launcher, "_shared_environment_services",
                                          return_value={"web", "worker", "smtp-relay"}):
            self.assertEqual(self.launcher._lifecycle_expectation(plan)["recreate"], ["smtp-relay", "web", "worker"])
        plan["celery_env_services"] = ["web"]
        with _in(self.root):
            self.assertEqual(self.launcher._lifecycle_expectation(plan)["recreate"], ["web"])


class FixRunTests(_FixRun):
    def test_the_fix_is_listed_applied_and_reported(self):
        self.write("compose.yml", WALKED_DB_APART)
        listed = []
        plan = self.plan(celery_env_files=["compose.yml"], celery_env_services=["x-environment"])
        args = types.SimpleNamespace(yes=True, file="", dev=False, no_recreate=False)
        with _in(self.root), patch.object(self.launcher, "_fix_plan", return_value=plan), \
                patch("composer.confirmation.confirm", side_effect=lambda title, lines, **_k: listed.extend(lines) or True), \
                patch.object(celery_env, "migrate", partial(celery_env.migrate, command_runner=compose_model.docker)), \
                patch.object(self.launcher, "_container_states", return_value=[]):
            self.launcher._capture_lifecycle = False
            fixes = self.launcher._maybe_fix(args, [])
        self.assertTrue(any(line.startswith("Remove the old scaffold's CELERY_BROKER_URL") for line in listed), listed)
        entry = next(fix for fix in fixes if fix["name"] == "fix:celery-env")
        self.assertEqual(entry["level"], OK, entry)
        self.assertNotIn("CELERY_", (self.root / "compose.yml").read_text(encoding="utf-8"))

    def test_a_read_only_compose_file_fails_the_repair_with_its_step(self):
        path = self.write("compose.yml", WALKED_DB_APART)
        path.chmod(0o444)
        self.addCleanup(path.chmod, 0o644)
        fixes = self.run_fix(self.plan(celery_env_files=["compose.yml"], celery_env_services=["x-environment"]))
        entry = next(fix for fix in fixes if fix["name"] == "fix:celery-env")
        self.assertNotEqual(entry["level"], OK)
        self.assertIn("by hand", entry["manual"])
        self.assertIn("CELERY_BROKER_URL", path.read_text(encoding="utf-8"))


class RecheckTests(_Project):
    def test_a_confirmed_fix_in_a_deploy_folder_drops_the_warning(self):
        self.write("compose.yml", celery_env.transform([WALKED_DB_APART])[0])
        self.launcher.services = []
        self.launcher._fix_confirmed = True
        results = [{"level": WARN, "name": "scaffold-drift", "message": "before"}]
        with _in(self.root), patch.object(self.launcher, "compose_config_json", return_value={"services": {}}):
            self.launcher._recheck_after_fix(results)
        self.assertEqual(results, [])


class PlanTests(_Project):
    def test_the_operations_preview_lists_the_repair(self):
        from composer import ops

        self.write("compose.yml", WALKED_DB_APART)
        with _in(self.root):
            repairs = ops._celery_env_repair(self.launcher)
        self.assertEqual([repair["name"] for repair in repairs], ["celery-env"])
        self.assertIn("CELERY_RESULT_BACKEND", repairs[0]["diff"])
        self.write("compose.yml", WALKED)
        with _in(self.root):
            self.assertEqual(ops._celery_env_repair(self.launcher), [])


if __name__ == "__main__":
    unittest.main()
