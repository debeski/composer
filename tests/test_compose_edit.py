"""An edit to a Compose file changes the variable it means to change and nothing else, or the file stays as it was."""

import os
import unittest
from unittest.mock import patch

from composer import admin_pass_env, compose_edit, dlux_key_env, signin_env, update_policy_env
from composer.checkup import WARN
from composer.stack_cleanup import StackCleanupError, _stage_candidate
from tests import compose_model
from tests.test_check_round2 import _in, _Project

GOOGLE = {"DLUX_GOOGLE_ID": "id", "DLUX_GOOGLE_SECRET": "secret"}
FLOW = ("services:\n  web:\n    image: app\n    environment: {\n      DJANGO_SECRET_KEY: \"x\",\n"
        "      POSTGRES_USER: admin\n    }\n")
FOLDED = ("services:\n  web:\n    image: app\n    environment:\n      DJANGO_SECRET_KEY: >-\n"
          "        ${DJANGO_SECRET_KEY:-local}\n      POSTGRES_USER: admin\n")
COMMAND = ("services:\n  web:\n    image: app\n    command:\n      - sh\n      - -c\n      - |\n"
           "        export X=1\n        DJANGO_SECRET_KEY=build-only python manage.py collectstatic\n"
           "    environment:\n      DJANGO_SECRET_KEY: ${DJANGO_SECRET_KEY:-local}\n")
BUILD = ("services:\n  web:\n    build:\n      context: .\n      args:\n        DJANGO_SECRET_KEY: build-only\n"
         "    environment:\n      DJANGO_SECRET_KEY: ${DJANGO_SECRET_KEY:-local}\n")
OTHER_LINES = ("services:\n  web:\n    image: app\n    command: >\n      sh -c '\n"
               "      DJANGO_SECRET_KEY=build-only python manage.py check'\n    environment: *shared\n")


class EnvironmentTests(unittest.TestCase):
    def names(self, body):
        found = compose_edit.environment("  web:\n" + body)
        return found and [(entry.name, entry.plain) for entry in found.entries]

    def test_a_mapping_and_a_list_are_read(self):
        self.assertEqual(self.names("    environment:\n      <<: *de\n      A: 1\n      # B: 2\n      \"C\": \"x # y\"  # why\n"),
                         [("", False), ("A", True), ("C", True)])
        self.assertEqual(self.names("    environment:\n    - A=1\n    - \"B=2\"\n    - C\n    image: x\n"),
                         [("A", True), ("B", True), ("C", True)])
        self.assertEqual(self.names("    environment: &env\n      A: 1\n"), [("A", True)])

    def test_a_value_that_goes_on_is_no_place_for_a_line(self):
        for value in (">-\n        x", "|\n        x", "\"x\n        y\"", "x\n        y", "{a: b}", "[a]"):
            with self.subTest(value=value):
                self.assertEqual(self.names(f"    environment:\n      A: {value}\n      B: 1\n"), [("A", False), ("B", True)])

    def test_what_it_cannot_place_is_not_read(self):
        for body in (
            "    environment: {A: 1}\n", "    environment: *env\n", "    environment: [A=1]\n", "    environment:\n",
            "    environment:\n      A: 1\n      A: 2\n", "    environment:\n\t  A: 1\n", "    environment:\n      A: 1\n      - B=2\n",
            "    environment:\n      A: 1\n    environment:\n      B: 1\n", "    build:\n      environment:\n        A: 1\n",
            "    environment:\n      ? A\n      : 1\n",
        ):
            with self.subTest(body=body):
                self.assertIsNone(self.names(body))


class _Repair(_Project):
    def write_stack(self, text):
        path = self.write("compose.yml", text)
        return path, path.read_bytes()

    def model(self, environ=None):
        return compose_model.resolve([self.root / "compose.yml"], environ)["services"]


class StagedCopyTests(_Project):
    def test_a_copy_a_full_disk_cut_short_is_removed(self):
        source = self.root / "compose.yml"
        source.write_text("services: {}\n", encoding="utf-8")
        before = sorted(path.name for path in self.root.iterdir())
        with patch("composer.stack_cleanup.candidate_files.os.fsync", side_effect=OSError(28, "No space left on device")):
            with self.assertRaises(OSError):
                _stage_candidate(source, "services: {web: {}}\n")
        self.assertEqual(sorted(path.name for path in self.root.iterdir()), before)


class DluxKeyTests(_Repair):
    def migrate(self, **kwargs):
        return dlux_key_env.migrate(self.root, ["compose.yml"], command_runner=compose_model.docker, **kwargs)

    def test_a_flow_style_environment_is_left_for_the_operator(self):
        for text in (FLOW, FOLDED, OTHER_LINES.replace("environment: *shared", "environment:\n      A: 1")):
            with self.subTest(text=text):
                path, before = self.write_stack(text)
                self.assertFalse(self.migrate()["applied"])
                self.assertEqual(path.read_bytes(), before)

    def test_a_command_and_build_arguments_keep_their_text(self):
        for text in (COMMAND, BUILD):
            with self.subTest(text=text):
                self.write_stack(text)
                before = self.model()
                self.assertTrue(self.migrate()["applied"])
                after = self.model()
                self.assertEqual(after["web"]["environment"].pop("DLUX_KEY"), "")
                self.assertEqual(after, before)

    def test_a_key_another_file_already_gives_is_not_blanked(self):
        self.write_stack("services:\n  web:\n    environment:\n      DJANGO_SECRET_KEY: x\n      DLUX_KEY: mine\n")
        self.write("compose.dev.yml", "services:\n  web:\n    environment:\n      DJANGO_SECRET_KEY: dev\n")
        outcome = dlux_key_env.migrate(self.root, ["compose.yml", "compose.dev.yml"], command_runner=compose_model.docker)
        self.assertFalse(outcome["applied"])

    def test_a_result_that_changes_anything_else_is_refused_and_nothing_is_written(self):
        path, before = self.write_stack(COMMAND)
        broken = COMMAND.replace("    environment:\n", "    user: root\n    environment:\n      DLUX_KEY: x\n")
        with patch.object(dlux_key_env, "_apply", return_value=(broken, ["web"])), \
                self.assertRaises(StackCleanupError) as caught:
            self.migrate()
        self.assertIn("services.web.user", str(caught.exception))
        self.assertIn("DLUX_KEY: ${DLUX_KEY:-}", str(caught.exception))
        self.assertEqual(path.read_bytes(), before)
        self.assertEqual([entry.name for entry in self.root.iterdir()], ["compose.yml"])

    def test_a_stack_compose_cannot_read_is_left_alone(self):
        path, before = self.write_stack(COMMAND + "    labels: {a: 1, a: 2}\n")
        with self.assertRaises(StackCleanupError):
            self.migrate()
        self.assertEqual(path.read_bytes(), before)

    def test_check_names_the_line_where_the_repair_cannot_add_it(self):
        shared = "x-app: &app\n  DJANGO_SECRET_KEY: x\nservices:\n  web:\n    environment:\n      <<: *app\n"
        passed = "services:\n  web:\n    environment:\n      - DJANGO_SECRET_KEY\n"
        for text, by_hand in ((FLOW, True), (FOLDED, True), (shared, True), (COMMAND, False), (passed, False)):
            with self.subTest(text=text), _in(self.root), patch.dict(os.environ, {"DLUX_KEY": "k" * 48}):
                self.write_stack(text)
                with patch.object(self.launcher, "_stack_on_dlux", return_value=True), \
                        patch.object(self.launcher, "_dlux_key_state", return_value={}), \
                        patch.object(self.launcher, "compose_config_json", return_value={"services": self.model()}):
                    result = self.launcher._check_dlux_key()
                self.assertEqual(result["level"], WARN)
                self.assertEqual("DLUX_KEY: ${DLUX_KEY:-}" in result["fix"], by_hand, result["fix"])
                self.assertEqual("check --fix" in result["fix"], not by_hand)


class SignInTests(_Repair):
    def migrate(self, values=GOOGLE):
        return signin_env.migrate(self.root, ["compose.yml"], values, command_runner=compose_model.docker)

    def test_a_flow_style_or_folded_block_is_left_for_the_operator(self):
        for text in (FLOW, FOLDED):
            with self.subTest(text=text):
                path, before = self.write_stack(text)
                self.assertFalse(self.migrate()["applied"])
                self.assertEqual(path.read_bytes(), before)

    def test_both_names_together_leave_one(self):
        self.write_stack("services:\n  web:\n    environment:\n      DLUX_KEY: x\n"
                         "      DLUX_SIGNIN_GOOGLE_CLIENT_ID: ${DLUX_SIGNIN_GOOGLE_CLIENT_ID:-}\n"
                         "      DLUX_GOOGLE_ID: ${DLUX_GOOGLE_ID:-}\n")
        self.assertTrue(self.migrate()["applied"])
        environment = self.model(GOOGLE)["web"]["environment"]
        self.assertEqual(environment["DLUX_GOOGLE_ID"], "id")
        self.assertFalse(set(signin_env.RENAMED) & set(environment))

    def test_a_command_keeps_its_text(self):
        self.write_stack(COMMAND)
        before = self.model()
        self.assertTrue(self.migrate()["applied"])
        after = self.model()
        for key in signin_env.KEYS:
            after["web"]["environment"].pop(key)
        self.assertEqual(after, before)

    def test_a_value_written_in_another_file_is_not_blanked(self):
        self.write_stack("services:\n  web:\n    environment:\n      DLUX_KEY: x\n      DLUX_GOOGLE_ID: mine\n")
        self.write("compose.dev.yml", "services:\n  web:\n    environment:\n      DLUX_KEY: dev\n")
        files = ["compose.yml", "compose.dev.yml"]
        self.assertTrue(signin_env.migrate(self.root, files, GOOGLE, command_runner=compose_model.docker)["applied"])
        model = compose_model.resolve([self.root / name for name in files], GOOGLE)
        self.assertEqual(model["services"]["web"]["environment"]["DLUX_GOOGLE_ID"], "mine")


class OtherRepairsTests(_Repair):
    def test_a_default_in_build_arguments_is_not_rewritten(self):
        path, before = self.write_stack(
            "services:\n  web:\n    build:\n      args:\n        ADMIN_PASS: ${ADMIN_PASS:-admin}\n"
            "    environment:\n      ADMIN_PASS: ${ADMIN_PASS:-admin}\n")
        with self.assertRaises(StackCleanupError):
            admin_pass_env.migrate(self.root, ["compose.yml"], command_runner=compose_model.docker)
        self.assertEqual(path.read_bytes(), before)

    def test_a_policy_line_that_lands_in_a_folded_value_is_refused(self):
        path, before = self.write_stack(
            "services:\n  web:\n    environment:\n      A: \"x\n        y\"\n      - broken\n")
        with self.assertRaises(StackCleanupError):
            update_policy_env.migrate(self.root, ["compose.yml"], command_runner=compose_model.docker)
        self.assertEqual(path.read_bytes(), before)


if __name__ == "__main__":
    unittest.main()
