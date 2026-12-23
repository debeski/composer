"""``DLUX_KEY``: who receives it, what `check` says, and a new key that is shown once and nowhere else."""

import io
import json
import os
import unittest
from pathlib import Path
from unittest.mock import patch

from composer import dlux_key_env, guidance
from composer import worker_migration as wm
from composer.checkup import FAIL, OK, WARN
from composer.confirmation import confirm  # noqa: F401 - patched where checkup imports it
from tests import compose_model
from tests.test_check_round2 import SCHEMA_4, _in, _Project

COMPOSE = wm.migrate_compose((SCHEMA_4 / "compose.yml").read_text(encoding="utf-8"))
KEY = "k" * 48
READERS = ["smtp-relay", "web", "worker"]


def locked(key=KEY, **changes):
    return {"locked": True, "fingerprint": dlux_key_env.fingerprint(key), "first_release": "1.19.0b1", **changes}


class TransformTests(unittest.TestCase):
    def test_each_reader_gets_one_line_beside_the_secret_key_and_nothing_else_changes(self):
        text, added = dlux_key_env._apply(COMPOSE)
        self.assertTrue(set(READERS) <= set(added), added)
        self.assertNotIn("db", added)
        new = [line for line in text.splitlines() if "DLUX_KEY" in line]
        self.assertEqual(len(new), len(added))
        self.assertEqual("\n".join(line for line in text.splitlines() if "DLUX_KEY" not in line) + "\n", COMPOSE)
        lines = text.splitlines()
        for index, line in enumerate(lines):
            if "DLUX_KEY" in line:
                self.assertIn("DJANGO_SECRET_KEY", lines[index - 1])
        self.assertEqual(dlux_key_env._apply(text), (text, []))

    def test_the_list_form_and_a_service_that_has_it(self):
        text = ("services:\n  web:\n    environment:\n      - DJANGO_SECRET_KEY=${DJANGO_SECRET_KEY}\n"
                "  worker:\n    environment:\n      DJANGO_SECRET_KEY: x\n      DLUX_KEY: mine\n"
                "  cache:\n    environment:\n      A: b\n")
        result, added = dlux_key_env._apply(text)
        self.assertEqual(added, ["web"])
        self.assertIn("      - DJANGO_SECRET_KEY=${DJANGO_SECRET_KEY}\n      - DLUX_KEY=${DLUX_KEY:-}\n", result)

    def test_the_fingerprint_is_djangoluxs(self):
        # dlux.sealing.fingerprint("k" * 48)
        self.assertEqual(dlux_key_env.fingerprint(KEY), "23372947ab4a01d09f744bc0fa0f9c20")
        self.assertEqual(dlux_key_env.fingerprint(""), "")

    def test_a_release_that_cannot_be_read_is_not_refused(self):
        for release, expected in (("1.18.10", True), ("1.19.0b1", False), ("1.20.0", False), ("", False), ("x", False)):
            self.assertEqual(dlux_key_env.unopenable(locked(), release), expected, release)
        self.assertFalse(dlux_key_env.unopenable({}, "1.18.10"))


class MigrateTests(_Project):
    def test_the_original_is_archived_line_endings_kept_and_no_key_is_written(self):
        self.write("compose.yml", COMPOSE.replace("\n", "\r\n"))
        secrets = self.write(".secrets/.env", f"DLUX_KEY={KEY}\n")
        before = secrets.stat().st_mtime_ns
        outcome = dlux_key_env.migrate(self.root, ["compose.yml"], command_runner=compose_model.docker)
        self.assertTrue(outcome["applied"])
        data = (self.root / "compose.yml").read_bytes()
        self.assertNotIn(b"\n", data.replace(b"\r\n", b""))
        self.assertNotIn(KEY.encode(), data)
        self.assertEqual(secrets.stat().st_mtime_ns, before)
        self.assertEqual(len(list(Path(outcome["backup_root"]).glob("dlux-key/compose.yml"))), 1)
        self.assertFalse(dlux_key_env.migrate(self.root, ["compose.yml"], command_runner=compose_model.docker)["applied"])


class _Stack(_Project):
    def setUp(self):
        super().setUp()
        env = patch.dict(os.environ, {}, clear=False)
        env.start()
        self.addCleanup(env.stop)
        os.environ.pop("DLUX_KEY", None)
        self.write("compose.yml", dlux_key_env.transform(COMPOSE))
        self.launcher.services = [*READERS, "db"]
        self.model = {"services": {name: {"environment": {"DJANGO_SECRET_KEY": "x", "DLUX_KEY": ""}} for name in READERS}}
        self.state = {}
        self.on_1_19 = True
        for name, value in (
            ("_stack_on_dlux", lambda floor: self.on_1_19), ("compose_config_json", lambda *a, **k: self.model),
            ("_dlux_key_state", lambda: self.state),
        ):
            patcher = patch.object(self.launcher, name, side_effect=value)
            patcher.start()
            self.addCleanup(patcher.stop)

    def secrets(self, text=""):
        return self.write(".secrets/.env", "DJANGO_SECRET_KEY=abc\n" + text)


class CheckTests(_Stack):
    def check_with(self, text=""):
        self.secrets(text)
        with _in(self.root):
            return self.launcher._check_dlux_key()

    def test_a_stack_before_1_19_hears_nothing(self):
        self.on_1_19 = False
        self.assertIsNone(self.check_with())

    def test_what_check_says(self):
        result = self.check_with()
        self.assertEqual(result["level"], WARN)
        self.assertIn("check --fix' at a terminal", result["fix"])
        self.assertEqual(self.check_with("DLUX_KEY=short\n")["level"], WARN)
        result = self.check_with(f"DLUX_KEY={KEY}\n")
        self.assertEqual(result["level"], OK)
        self.assertNotIn(KEY, json.dumps(result))
        del self.model["services"]["worker"]["environment"]["DLUX_KEY"]
        self.assertIn("does not pass DLUX_KEY to worker", self.check_with(f"DLUX_KEY={KEY}\n")["message"])

    def test_a_lost_or_changed_key_is_a_failure_that_creates_none(self):
        self.state = locked()
        for text in ("", f"DLUX_KEY={'o' * 48}\n"):
            result = self.check_with(text)
            self.assertEqual(result["level"], FAIL)
            self.assertIn("creates none", result["fix"])
        quoted = self.check_with(f"DLUX_KEY='{KEY}'\n")
        self.assertEqual(quoted["level"], FAIL, "the containers get the quotes")
        self.assertIn("Remove the quotes", quoted["fix"])


class QuestionTests(_Stack):
    def ask(self, *answers, level=WARN, typed=(), text=""):
        self.secrets(text)
        shown, hidden = iter(answers), iter(typed)
        out = io.StringIO()
        with _in(self.root), patch.object(self.launcher, "build_compose_env", return_value={}), \
                patch("composer.guidance.ask_update_policy", return_value=None):
            self.launcher._ask_operator_questions(
                [{"name": "dlux-key", "level": level}], reader=lambda prompt: next(shown),
                secret_reader=lambda prompt: next(hidden), stream=out,
            )
        return self.launcher._operator_choices.get("DLUX_KEY"), out.getvalue()

    def test_a_new_key_is_long_random_and_not_in_the_question(self):
        first, text = self.ask("")
        self.assertGreaterEqual(len(first), 50)
        self.assertNotIn(first, text)
        self.assertTrue(self.launcher._created_dlux_key)
        self.assertNotEqual(first, self.ask("1")[0])

    def test_a_key_from_another_server_is_taken_and_checked(self):
        key, text = self.ask("2", typed=("short", "with space " + KEY, KEY))
        self.assertEqual(key, KEY)
        self.assertNotIn(KEY, text)
        self.assertFalse(self.launcher._created_dlux_key)

    def test_a_skip_is_listed(self):
        self.assertIsNone(self.ask("s")[0])
        self.assertIn("dlux-key", [entry["name"] for entry in self.launcher._skipped_questions])

    def test_nothing_is_asked_when_a_key_exists_or_the_old_one_is_lost(self):
        self.assertIsNone(self.ask(text=f"DLUX_KEY={KEY}\n")[0])
        self.assertIsNone(self.ask(level=FAIL)[0])


class WriteTests(_Stack):
    def write_choice(self, created=True, terminal=True):
        self.secrets()
        self.launcher._created_dlux_key = created
        err = io.StringIO()
        err.isatty = lambda: terminal
        with _in(self.root), patch("sys.stderr", err):
            result = self.launcher._write_operator_choices({"DLUX_KEY": KEY})
        return result, err.getvalue()

    def test_a_created_key_is_shown_once_at_a_terminal_and_is_in_no_report(self):
        result, shown = self.write_choice()
        self.assertEqual(result["level"], OK)
        self.assertEqual(shown.count(KEY), 1)
        self.assertNotIn(KEY, json.dumps(result))
        self.assertEqual((self.root / ".secrets/.env").read_text(), f"DJANGO_SECRET_KEY=abc\nDLUX_KEY={KEY}\n")
        self.assertEqual((self.root / ".secrets/.env").stat().st_mode & 0o777, 0o600)

    def test_without_a_terminal_it_points_at_the_file(self):
        result, shown = self.write_choice(terminal=False)
        self.assertNotIn(KEY, shown + json.dumps(result))
        self.assertIn("Copy the new DLUX_KEY", result["message"])

    def test_a_typed_key_is_not_echoed(self):
        self.assertNotIn(KEY, self.write_choice(created=False)[1])

    def test_the_confirmation_names_it_without_its_value(self):
        self.assertNotIn(KEY, self.launcher._shown_choice("DLUX_KEY", KEY))
        self.assertEqual(self.launcher._shown_choice("DLUX_FRONT_PROXY", "10.0.0.5"), "10.0.0.5")


class LifecycleTests(_Stack):
    def test_the_readers_are_recreated_and_the_database_is_not(self):
        self.launcher._operator_choices = {"DLUX_KEY": KEY}
        with _in(self.root):
            life = self.launcher._lifecycle_expectation({"dlux_key_files": ["compose.yml"], "dlux_key_services": READERS})
        self.assertEqual(life["recreate"], READERS)
