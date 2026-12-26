import contextlib
import io
import os
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from composer import stack_files
from composer.checkup import FAIL, OK, WARN, CheckupMixin
from composer.launcher import DockerComposeLauncher
from tests.test_send_files import CADDY, COMPOSE, NGINX


class OwnerTests(unittest.TestCase):
    def setUp(self):
        holder = tempfile.TemporaryDirectory()
        self.addCleanup(holder.cleanup)
        self.root = Path(holder.name).resolve()

    def say(self, text):
        (self.root / stack_files.FILENAME).write_text(text, encoding="utf-8")
        return stack_files.read(self.root)

    def test_the_server_owns_them_without_the_file(self):
        self.assertEqual(stack_files.read(self.root), (stack_files.SERVER, ""))

    def test_one_word_decides(self):
        self.assertEqual(self.say("repository\n"), (stack_files.REPOSITORY, ""))
        self.assertEqual(self.say("server\n"), (stack_files.SERVER, ""))
        for text in ("Repository", "\ufeffrepository\r\n", " REPOSITORY "):
            self.assertEqual(self.say(text), (stack_files.REPOSITORY, ""))

    def test_anything_else_is_named_and_nothing_is_written(self):
        for text in ("git", "", "repository\nserver\n"):
            with self.subTest(text):
                owner, problem = self.say(text)
                self.assertEqual(owner, stack_files.REPOSITORY)
                self.assertIn("must say server or repository", problem)

    def test_every_file_repair_has_words_for_it(self):
        self.assertEqual(set(stack_files.REPAIRS), {*CheckupMixin._FILE_REPAIRS, "stamp_repair"})
        self.assertFalse(set(CheckupMixin._FILE_REPAIRS) & set(CheckupMixin._SERVER_REPAIRS))


class RepairTests(unittest.TestCase):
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

    def fix(self, **server):
        launcher = DockerComposeLauncher()
        launcher.services = ["web", "worker", "caddy"]
        launcher._app_permissions_state = server.get("permissions")
        launcher._operator_choices = server.get("choices")
        arguments = SimpleNamespace(fix=True, yes=True, file="", dry_run=False, json=False)
        granted = {"name": "fix:app-permissions", "level": OK, "message": ""}
        with patch.object(launcher, "_stack_on_dlux", return_value=True), \
                patch.object(launcher, "_fix_app_permissions", return_value=granted) as grant, \
                patch("composer.send_files.migrate", return_value={"applied": False}) as migrate:
            fixes = launcher._maybe_fix(arguments, [])
        return {entry["name"]: entry for entry in fixes}, migrate, grant, launcher

    def test_the_server_s_own_files_are_repaired(self):
        _fixes, migrate, _grant, _launcher = self.fix()
        migrate.assert_called_once()

    def test_the_repository_s_files_are_named_and_left_alone(self):
        (self.root / stack_files.FILENAME).write_text("repository\n", encoding="utf-8")
        before = {path: path.read_bytes() for path in self.root.rglob("*") if path.is_file()}
        fixes, migrate, grant, _launcher = self.fix(
            permissions={"uid": 10001, "gid": 0, "wrong": 2, "missing": []}, choices={"DLUX_KEY": "x" * 40})
        migrate.assert_not_called()
        grant.assert_called_once()
        self.assertEqual(fixes["stack-files"]["level"], WARN)
        self.assertIn("downloads sent by the proxy", fixes["stack-files"]["message"])
        self.assertIn("in a checkout of the project", fixes["stack-files"]["fix"])
        after = {path: path.read_bytes() for path in self.root.rglob("*") if path.is_file()}
        self.assertEqual(after, before)

    def test_findings_send_the_reader_to_the_repository(self):
        results = [
            {"name": "send-files", "level": WARN, "message": "", "fix": "Run './start.sh check --fix' to do it."},
            {"name": "wrapper:start.sh", "level": WARN, "message": "", "fix": "Run './start.sh check --fix'."},
            {"name": "app-permissions", "level": FAIL, "message": "", "fix": "./start.sh check --fix adds it."},
            {"name": "front-proxy", "level": FAIL, "message": "", "fix": "Remove the quotes."},
        ]
        stack_files.redirect(results)
        self.assertEqual([entry["fix"] == stack_files.IN_THE_REPOSITORY for entry in results], [True, True, False, False])
        self.assertEqual(results[0]["manual"], "in the repository, then deploy")
        self.assertNotIn("manual", results[2])

    def test_the_card_keeps_the_diff_and_writes_no_file(self):
        entry = stack_files.for_the_repository({"name": "send-files", "files": ["compose.yml"], "diff": "+x", "note": "n"})
        self.assertEqual((entry["files"], entry["diff"]), ([], "+x"))
        self.assertIn("compose.yml", entry["note"])
        same = {"name": "app-permissions", "files": [], "diff": "", "note": "n"}
        self.assertEqual(stack_files.for_the_repository(same), same)

    def test_no_name_of_a_repair_reads_as_committing_a_value(self):
        self.assertLessEqual(set(stack_files.IN_THE_FILES), set(stack_files.REPAIRS))
        self.assertEqual(stack_files.describe(["dlux_key_files"]), "DLUX_KEY")
        self.assertEqual(stack_files.describe(["dlux_key_files", "redis_files"], repository=True),
                         "the lines that pass DLUX_KEY; the redis command")

    def test_advice_that_names_the_repository_already_is_left_alone(self):
        fix = f"{stack_files.IN_THE_REPOSITORY} And more."
        results = [{"name": "dlux-key", "level": WARN, "message": "", "fix": fix, "manual": "m"}]
        stack_files.redirect(results)
        self.assertEqual((results[0]["fix"], results[0]["manual"]), (fix, "m"))

    def test_an_updated_pin_says_how_long_it_lasts(self):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            DockerComposeLauncher.note_repository_pin()
            (self.root / stack_files.FILENAME).write_text("repository\n", encoding="utf-8")
            DockerComposeLauncher.note_repository_pin()
        self.assertEqual(out.getvalue().count("until the next deploy"), 1)


if __name__ == "__main__":
    unittest.main()
