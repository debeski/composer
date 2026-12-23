"""One reading of the secrets file: what ``docker run --env-file`` gives the containers."""

import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from composer import agent_protocol, env_file
from composer.checkup import WARN
from composer.launcher import DockerComposeLauncher

# Checked against Docker 29.10 (`docker run --rm --env-file FILE alpine env`).
TEXT = (
    "\ufeffFIRST=\"q\"\r\nTRAIL=x  \nLEAD= x\n  INDENT=x\nHASH=a # b\nEQUALS=a=b\nALONE\n#NO=1\n  #NOR=1\nEMPTY=\n"
    "\tTAB=x\nTWICE=1\nTWICE='2'\nVT=x\x0by\nONE=\"\n"
)
VALUES = {
    "FIRST": '"q"', "TRAIL": "x  ", "LEAD": " x", "INDENT": "x", "HASH": "a # b", "EQUALS": "a=b", "EMPTY": "",
    "TAB": "x", "TWICE": "'2'", "VT": "x\x0by", "ONE": '"',
}


class ReaderTests(unittest.TestCase):
    def setUp(self):
        holder = tempfile.TemporaryDirectory()
        self.addCleanup(holder.cleanup)
        self.path = Path(holder.name) / ".env"
        self.launcher = DockerComposeLauncher()
        previous = os.getcwd()
        os.chdir(holder.name)
        self.addCleanup(os.chdir, previous)

    def test_values_are_what_docker_gives(self):
        self.path.write_bytes(TEXT.encode("utf-8"))
        self.assertEqual(self.launcher.parse_env_file(self.path), VALUES)

    def test_the_executor_starts_the_stack_with_the_terminal_s_values(self):
        self.path.write_text('POSTGRES_PASSWORD="fake-1"\nADMIN_PASS=fake-2\'\n', encoding="utf-8")
        Path("compose.yml").write_text("services: {}\n", encoding="utf-8")
        self.launcher.active_compose_files = ["compose.yml"]
        with patch.dict(os.environ, {}, clear=True):
            self.assertEqual(self.launcher.resolve_secrets(), (True, ""))
            self.assertEqual((os.environ["POSTGRES_PASSWORD"], os.environ["ADMIN_PASS"]), ('"fake-1"', "fake-2'"))

    def test_check_names_a_quoted_value_and_never_shows_it(self):
        self.path.write_text("POSTGRES_PASSWORD=\"fake-1\"\nDLUX_KEY='fake-3'\nADMIN_PASS=fake-2'\n", encoding="utf-8")
        found = self.launcher._check_secret_quotes()
        self.assertEqual(found["level"], WARN)
        self.assertIn("POSTGRES_PASSWORD and DLUX_KEY in quotes", found["message"])
        self.assertNotIn("ADMIN_PASS", found["message"])
        self.assertNotIn("fake", json.dumps(found))
        self.path.write_text("POSTGRES_PASSWORD=fake-1\n", encoding="utf-8")
        self.assertIsNone(self.launcher._check_secret_quotes())

    def test_a_log_hides_a_quoted_secret_with_and_without_its_quotes(self):
        with patch.dict(os.environ, {"COMPOSER_INHERITED_SECRET_KEYS": "A_KEY", "A_KEY": '"fake-1"'}):
            self.assertNotIn("fake-1", agent_protocol.redact_text('one fake-1 two "fake-1"'))

    def test_is_quoted(self):
        self.assertEqual([env_file.is_quoted(value) for value in ('"a"', "'a'", ' "a" ', '"', "a'", "\"a'", "")],
                         [True, True, True, False, False, False, False])


if __name__ == "__main__":
    unittest.main()
