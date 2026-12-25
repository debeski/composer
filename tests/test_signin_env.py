"""``DLUX_GOOGLE_*``, ``DLUX_APPLE_*``: passed to web and worker only, Apple's key mounted only when it is there."""

import json
import os
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from composer import dlux_key_env, signin_env, stack_files
from composer import worker_migration as wm
from composer.checkup import OK, WARN
from composer.launcher import DockerComposeLauncher
from tests import compose_model
from tests.test_check_round2 import SCHEMA_4, _in, _Project

COMPOSE = dlux_key_env.transform(wm.migrate_compose((SCHEMA_4 / "compose.yml").read_text(encoding="utf-8")))
MOUNT = "- ./.secrets/signin-apple.p8:/etc/dlux/signin-apple.p8:ro"
GOOGLE = {"DLUX_GOOGLE_ID": "id", "DLUX_GOOGLE_SECRET": "GOCSPX-secret"}
APPLE = {signin_env.KEY_FILE: signin_env.EXAMPLE}


class TransformTests(unittest.TestCase):
    def test_only_web_and_worker_gain_the_six_lines(self):
        text, changed = signin_env._apply(COMPOSE)
        self.assertEqual(changed, ["web", "worker"])
        ours = ("DLUX_GOOGLE_", "DLUX_APPLE_")
        added = [line for line in text.splitlines() if any(prefix in line for prefix in ours)]
        self.assertEqual(len(added), 12)
        self.assertEqual("\n".join(line for line in text.splitlines() if not any(p in line for p in ours)) + "\n", COMPOSE)
        self.assertIn("DLUX_KEY: ${DLUX_KEY:-}\n      DLUX_GOOGLE_ID: ${DLUX_GOOGLE_ID:-}", text)
        self.assertEqual(signin_env._apply(text), (text, []))

    def test_the_key_is_mounted_once_after_the_last_entry(self):
        text, _ = signin_env._apply(COMPOSE, ".secrets/signin-apple.p8", signin_env.EXAMPLE)
        self.assertEqual(text.count(MOUNT), 2)
        lines = text.splitlines()
        for index, line in enumerate(lines):
            if MOUNT in line:
                self.assertIn("dlux-runtime", lines[index - 1])
                self.assertEqual(line.index("-"), lines[index - 1].index("-"))
        self.assertEqual(signin_env._apply(text, ".secrets/signin-apple.p8", signin_env.EXAMPLE), (text, []))

    def test_the_scaffolds_commented_line_is_uncommented(self):
        text = ("services:\n  web:\n    volumes:\n      - a:/a\n      # Sign in with Apple\n"
                f"      # {MOUNT}\n    environment:\n      DLUX_KEY: x\n")
        result, _ = signin_env._apply(text, ".secrets/signin-apple.p8", signin_env.EXAMPLE)
        self.assertIn(f"      - a:/a\n      # Sign in with Apple\n      {MOUNT}\n    environment:\n", result)

    def test_long_entries_lists_at_the_keys_own_indent_and_overrides(self):
        def mounted(volumes, environment="    environment:\n    - DLUX_KEY=x\n"):
            return signin_env._apply(f"services:\n  web:\n{volumes}{environment}", ".secrets/k.p8", "/etc/dlux/k.p8")[0]

        entry = "- ./.secrets/k.p8:/etc/dlux/k.p8:ro\n"
        self.assertIn("        target: /b\n      " + entry + "    environment:", mounted(
            "    volumes:\n      - type: bind\n        source: b\n        target: /b\n"))
        self.assertIn("    - a:/a\n    " + entry + "    environment:", mounted("    volumes:\n    - a:/a\n"))
        # An override file: a list that replaces the base one needs the line, one that adds to it does not.
        self.assertIn(entry, mounted("    volumes: !override\n      - a:/a\n", ""))
        self.assertNotIn(entry, mounted("    volumes:\n      - a:/a\n", ""))
        already = "    volumes:\n      - ./other.p8:/etc/dlux/k.p8:ro\n"
        self.assertNotIn(entry, mounted(already))

    def test_only_a_plain_name_in_the_one_folder_is_mounted(self):
        self.assertEqual(signin_env.host_file(signin_env.EXAMPLE), ".secrets/signin-apple.p8")
        for path in ("", "/etc/dlux/../shadow", "/etc/dlux/a/b.p8", "/app/key.p8", "/etc/dlux/.env", "/etc/dlux/a b"):
            self.assertEqual(signin_env.host_file(path), "", path)


class StackTests(_Project):
    def setUp(self):
        super().setUp()
        clean = patch.dict(os.environ, {}, clear=False)
        clean.start()
        self.addCleanup(clean.stop)
        for key in signin_env.KEYS:
            os.environ.pop(key, None)
        self.write("compose.yml", COMPOSE)
        self.on_1_19 = True
        self.passed, self.mounts = set(), []
        for name, value in (
            ("_stack_on_dlux", lambda floor: self.on_1_19),
            ("compose_config_json", lambda *a, **k: {"services": {
                name: {"environment": {key: "" for key in self.passed}, "volumes": self.mounts}
                for name in signin_env.READERS}}),
        ):
            patcher = patch.object(self.launcher, name, side_effect=value)
            patcher.start()
            self.addCleanup(patcher.stop)

    def secrets(self, values):
        self.write(".secrets/.env", "".join(f"{key}={value}\n" for key, value in values.items()))

    def check_with(self, values):
        self.secrets(values)
        with _in(self.root):
            return self.launcher._check_signin_env()

    def test_the_beta_names_are_renamed_in_the_stack_and_named_in_the_secrets_file(self):
        # What the 1.13.0b1/b2 repair wrote: the six lines in web and worker, under the beta names.
        released = signin_env._apply(COMPOSE)[0]
        beta = released
        for old, new in signin_env.RENAMED.items():
            beta = beta.replace(new, old)
        text, changed = signin_env._apply(beta)
        self.assertEqual(changed, ["web", "worker"])
        self.assertNotIn("DLUX_SIGNIN_", text)
        self.assertEqual(text, released, "renamed, and nothing doubled")
        result = self.check_with({"DLUX_SIGNIN_GOOGLE_CLIENT_SECRET": "GOCSPX-old"})
        self.assertEqual(result["level"], WARN)
        self.assertIn("DLUX_SIGNIN_GOOGLE_CLIENT_SECRET to DLUX_GOOGLE_SECRET", result["fix"])
        self.assertNotIn("GOCSPX", json.dumps(result))

    def test_nothing_is_said_or_changed_while_none_is_set(self):
        self.assertIsNone(self.check_with({"DLUX_GOOGLE_ID": ""}))
        self.assertEqual(signin_env.preview(self.root, ["compose.yml"], {})["files"], [])
        self.on_1_19 = False
        self.assertIsNone(self.check_with(GOOGLE))

    def test_a_value_that_does_not_arrive_is_named_without_its_content(self):
        result = self.check_with(GOOGLE)
        self.assertEqual(result["level"], WARN)
        self.assertIn("to web and worker", result["message"])
        self.assertNotIn("GOCSPX", json.dumps(result))
        self.passed = set(GOOGLE)
        self.assertEqual(self.check_with(GOOGLE)["level"], OK)

    def test_apples_key_file_must_be_there_and_mounted(self):
        self.passed = set(APPLE)
        result = self.check_with(APPLE)
        self.assertIn("no such file", result["message"])
        self.assertEqual(signin_env._plan(self.root, ["compose.yml"], APPLE, True)[0][self.root / "compose.yml"].count(MOUNT), 0)
        self.write(".secrets/signin-apple.p8", "key")
        result = self.check_with(APPLE)
        self.assertIn("not mounted in web and worker", result["message"])
        self.assertIn("check --fix", result["fix"])
        self.mounts = [{"type": "bind", "source": "/srv/.secrets/signin-apple.p8", "target": signin_env.EXAMPLE}]
        self.assertEqual(self.check_with(APPLE)["level"], OK)
        self.mounts = []
        result = self.check_with({signin_env.KEY_FILE: "/app/key.p8"})
        self.assertIn(signin_env.EXAMPLE, result["fix"])
        # A folder Docker made in the place of a missing file is not the key.
        (self.root / ".secrets/signin-apple.p8").rename(self.root / "moved.p8")
        (self.root / ".secrets/signin-apple.p8").mkdir()
        self.assertIn("no such file", self.check_with(APPLE)["message"])

    def test_where_a_pipeline_owns_the_files_a_value_or_key_file_is_never_for_the_repository(self):
        self.write(stack_files.FILENAME, "repository\n")

        def advice(values):
            result = self.check_with(values)
            stack_files.redirect([result])
            return result

        self.assertEqual(advice(GOOGLE)["fix"], stack_files.IN_THE_REPOSITORY)
        old = advice({"DLUX_SIGNIN_GOOGLE_CLIENT_SECRET": "made-up"})
        self.passed = set(APPLE)
        for result in (old, advice(APPLE), advice({signin_env.KEY_FILE: "/app/key.p8"})):
            with self.subTest(result["message"]):
                self.assertIn(stack_files.SETTINGS, result["fix"])
                self.assertIn(stack_files.SETTINGS, result["manual"])
                self.assertIn("Never commit", result["fix"])
                self.assertNotIn("check --fix", result["fix"])
        self.write(".secrets/signin-apple.p8", "key")
        self.assertEqual(advice(APPLE)["fix"], stack_files.IN_THE_REPOSITORY)

    def test_the_repair_archives_the_original_and_copies_no_value(self):
        self.write(".secrets/signin-apple.p8", "key")
        values = {**GOOGLE, **APPLE}
        outcome = signin_env.migrate(self.root, ["compose.yml"], values, command_runner=compose_model.docker)
        self.assertEqual((outcome["applied"], outcome["services"]), (True, ["web", "worker"]))
        text = (self.root / "compose.yml").read_text(encoding="utf-8")
        self.assertEqual(text.count(MOUNT), 2)
        self.assertNotIn("GOCSPX", text)
        archived = Path(outcome["backup_root"]) / "signin-env/compose.yml"
        self.assertEqual(archived.read_text(encoding="utf-8"), COMPOSE)
        self.assertFalse(signin_env.migrate(self.root, ["compose.yml"], values, command_runner=compose_model.docker)["applied"])

    def test_only_the_two_readers_are_recreated(self):
        self.launcher.services = ["web", "worker", "smtp-relay", "db"]
        with _in(self.root):
            life = self.launcher._lifecycle_expectation(
                {"signin_env_files": ["compose.yml"], "signin_env_services": ["web", "worker"]})
        self.assertEqual(life["recreate"], ["web", "worker"])

    def test_the_operations_panel_previews_it(self):
        from composer.ops import _signin_env_repair

        self.secrets(GOOGLE)
        with _in(self.root):
            (repair,) = _signin_env_repair(self.launcher)
            self.assertEqual(repair["files"], ["compose.yml"])
            self.assertNotIn("GOCSPX", json.dumps(repair))
            self.on_1_19 = False
            self.assertEqual(_signin_env_repair(self.launcher), [])


class KeyAccessTests(_Project):
    """The plan is made before the key is mounted, so the access to it is granted after the mount, in the same run."""

    def fix(self, state):
        launcher = DockerComposeLauncher()
        launcher.services = ["web", "worker"]
        launcher._app_permissions_state = None
        outcome = {"applied": True, "services": ["web", "worker"], "files": ["compose.yml"], "backup_root": "/x"}

        def rescan(deep=False):
            launcher._app_permissions_state = state

        arguments = SimpleNamespace(fix=True, yes=True, file="", dry_run=False, json=False)
        planned = {"files": ["compose.yml"], "services": ["web", "worker"]}
        with _in(self.root), patch.object(launcher, "_stack_on_dlux", return_value=True), \
                patch.object(launcher, "_check_app_permissions", side_effect=rescan) as scan, \
                patch("composer.signin_env.preview", return_value=planned), \
                patch("composer.signin_env.migrate", return_value=outcome), \
                patch("composer.send_files.preview", return_value={"files": []}), \
                patch.object(launcher, "_fix_app_permissions", return_value={"name": "fix:app-permissions", "level": OK, "message": ""}) as grant:
            launcher._maybe_fix(arguments, [])
        return scan, grant

    def test_a_key_the_app_cannot_read_is_granted(self):
        state = {"uid": 10001, "gid": 0, "wrong": 1, "missing": []}
        scan, grant = self.fix(state)
        scan.assert_called_once_with(deep=True)
        grant.assert_called_once_with(state)

    def test_nothing_more_happens_when_the_app_reads_it_already(self):
        _scan, grant = self.fix({"uid": 10001, "gid": 0, "wrong": 0, "missing": []})
        grant.assert_not_called()

if __name__ == "__main__":
    unittest.main()
