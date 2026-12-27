"""This repository is public: no tracked file names a private project, customer or server.

The names themselves must not be published either, so they are not in this file. They are
regular expressions, one a line, in ``.xclude/private-names.txt`` of the DjangoLux checkout
beside this one: one list for both repositories. Where that file is missing (a clone,
GitHub's checks) the test is skipped.
"""

import re
import subprocess
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def _git(*args):
    return subprocess.run(["git", *args], cwd=ROOT, capture_output=True, text=True, check=True).stdout


class PrivateNamesTests(unittest.TestCase):
    def test_no_tracked_file_names_a_private_project(self):
        try:
            # Every worktree shares the first checkout's `.git`: its folder's parent holds both repositories.
            first = Path(_git("rev-parse", "--path-format=absolute", "--git-common-dir").strip()).parent
            listed = first.parents[1] / "pkg-django-lux" / "main" / ".xclude" / "private-names.txt"
            names = listed.read_text(encoding="utf-8").splitlines()
        except (OSError, IndexError, subprocess.CalledProcessError):
            self.skipTest("the list of private names is not on this machine")
        names = [line.strip() for line in names if line.strip() and not line.startswith("#")]
        self.assertTrue(names, "the list of private names is empty")
        pattern = re.compile("|".join(f"(?:{name})" for name in names), re.IGNORECASE)
        hits = []
        for name in filter(None, _git("ls-files", "-z").split("\0")):
            path = ROOT / name
            if not path.is_file():
                continue
            if pattern.search(name):
                hits.append(name)
            try:
                text = path.read_text(encoding="utf-8")
            except UnicodeDecodeError:
                continue
            hits += [f"{name}:{number}" for number, line in enumerate(text.splitlines(), 1) if pattern.search(line)]
        self.assertEqual(hits, [], "these lines name something private")
