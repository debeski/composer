"""``DLUX_KEY``: who receives it, what `check` says, and a new key that is shown once and nowhere else."""

import io
import json
import os
import unittest
from pathlib import Path
from unittest.mock import patch

from composer import dlux_key_env, guidance, stack_files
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


class RepositoryTests(CheckTests):
    """The same findings where a pipeline writes the secrets file. The inherited tests pin the server's wording."""

    def advice(self, text=""):
        self.write(stack_files.FILENAME, "repository\n")
        result = self.check_with(text)
        stack_files.redirect([result])
        self.assertNotIn(KEY, json.dumps(result))
        self.assertNotIn("in the secrets file", result["fix"] + result["manual"])
        return result

    def without_lines(self, *services):
        self.write("compose.yml", COMPOSE)
        for name in services:
            del self.model["services"][name]["environment"]["DLUX_KEY"]

    def test_an_empty_value_goes_into_the_pipelines_settings(self):
        result = self.advice()
        self.assertIn("to the settings the pipeline writes to this server, keep a copy outside the server, then deploy",
                      result["fix"])
        self.assertIn("Never commit", result["fix"])
        self.assertNotIn("check --fix", result["fix"])
        self.assertNotIn("in the repository", result["fix"] + result["manual"])
        for declined in (False, True):
            with self.subTest(declined=declined):
                closing = dict(guidance.summary([result], [], [], declined=declined)["still"])
                self.assertEqual(closing["dlux-key"], result["manual"])
        self.assertIn("add DLUX_KEY", result["manual"])

    def test_missing_lines_are_a_change_in_the_repository(self):
        self.without_lines(*READERS)
        result = self.advice(f"DLUX_KEY={KEY}\n")
        self.assertEqual(result["fix"], stack_files.IN_THE_REPOSITORY)
        self.assertEqual(result["manual"], "in the repository, then deploy")

    def test_both_missing_names_both_places(self):
        self.without_lines(*READERS)
        result = self.advice()
        self.assertTrue(result["fix"].startswith(stack_files.IN_THE_REPOSITORY))
        self.assertIn("Add DLUX_KEY (at least 32 random characters) to the settings", result["fix"])
        self.assertIn("is not set either", result["message"])
        self.assertIn("in the repository, add DLUX_KEY", result["manual"])
        for declined in (False, True):
            closing = dict(guidance.summary([result], [], [], declined=declined)["still"])
            self.assertEqual(closing["dlux-key"], result["manual"])

    def test_a_line_only_a_person_can_add_is_still_named(self):
        self.without_lines("web")
        with patch("composer.dlux_key_env.preview", return_value={"services": []}):
            result = self.advice(f"DLUX_KEY={KEY}\n")
        self.assertTrue(result["fix"].startswith("Change it in the repository, not here, and deploy. Add the line"))
        self.assertNotIn("check --fix", result["fix"])

    def test_a_short_lost_or_quoted_key_is_corrected_in_the_settings(self):
        self.assertIn("a longer random DLUX_KEY in the settings", self.advice("DLUX_KEY=short\n")["fix"])
        self.state = locked()
        lost = self.advice()
        self.assertIn("this stack had back in the settings", lost["fix"])
        self.assertIn("creates none", lost["fix"])
        self.assertIn("quotes around DLUX_KEY in the settings", self.advice(f"DLUX_KEY='{KEY}'\n")["fix"])

    def test_the_card_says_where_the_value_goes(self):
        self.without_lines(*READERS)
        self.write(stack_files.FILENAME, "repository\n")
        for text, named in (("", True), (f"DLUX_KEY={KEY}\n", False)):
            self.secrets(text)
            with _in(self.root):
                entry = next(e for e in self._preview() if e["name"] == "dlux-key")
            self.assertEqual(entry["files"], [])
            self.assertIn("In the repository: compose.yml", entry["note"])
            self.assertEqual("Add DLUX_KEY" in entry["note"], named)

    def _preview(self):
        from types import SimpleNamespace

        from composer import ops

        return ops._dry_run_repairs(self.launcher, SimpleNamespace(file=""))[0]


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
