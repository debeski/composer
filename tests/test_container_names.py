"""The names and labels of the containers Composer starts itself: whose they are, what they do, never a clash or a secret."""

import ast
import os
import re
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from composer.container_names import container_flags

REPO = Path(__file__).resolve().parents[1]
#: What Docker takes for a name.
DOCKER_NAME = re.compile(r"[a-zA-Z0-9][a-zA-Z0-9_.-]+")

#: ``(folder, compose.yml or None, project part of the name)``, the same for the code and both wrappers.
PROJECTS = (
    ("decrees", None, "decrees-"),
    ("Decrees (old) 2", None, "decreesold2-"),
    ("مشروع", None, ""),
    ("-_app", None, "app-"),
    ("a" * 60, None, "a" * 40 + "-"),
    ("app", "name: decrees\nservices: {}\n", "decrees-"),
    ("app", 'name: "decrees"  # the live one\r\nservices: {}\r\n', "decrees-"),
    ("app", 'name: ""  # none\nservices: {}\n', "app-"),
    ("app", "name: ${PROJECT:-x}\nservices: {}\n", "app-"),
    ("app", "services:\n  web:\n    name: web\n", "app-"),
)
#: ``(command line, word in the name)``.
COMMANDS = (
    ((), "start"), (("check", "--fix", "-y"), "check"), (("-d", "-f", "x.yml", "update", "web"), "update"),
    (("agent", "update"), "agent-update"), (("dlux", "rollback", "--version", "1.20.1"), "dlux-rollback"),
    (("--down", "-v"), "down"), (("-u", "web"), "update"), (("stop",), "stop"), (("run", "-m", "web", "shell"), "run"),
    (("dlux", "s3cret"), "dlux-help"), (("s3cret",), "start"), (("--status-file", "s3cret"), "start"), (("-f",), "start"),
)


class _Folders(unittest.TestCase):
    def _folder(self, name, compose):
        holder = tempfile.TemporaryDirectory()
        self.addCleanup(holder.cleanup)
        folder = Path(holder.name) / name
        folder.mkdir()
        if compose is not None:
            (folder / "compose.yml").write_bytes(compose.encode("utf-8"))
        return folder


class NameFlagsTests(_Folders):
    def test_the_project_the_word_composer_the_purpose_and_a_random_ending(self):
        for folder, compose, project in PROJECTS:
            with self.subTest(folder=folder, compose=compose):
                flag, name = container_flags("version", self._folder(folder, compose))[:2]
                self.assertEqual(flag, "--name")
                self.assertRegex(name, "^" + re.escape(project) + "composer-version-[0-9a-f]{6}$")
                self.assertRegex(name, DOCKER_NAME)

    def test_two_at_once_have_two_names(self):
        names = [container_flags("version", REPO)[1] for _ in range(50)]
        self.assertGreater(len(set(names)), 48)

    def test_the_projects_name_in_the_environment_wins_as_in_compose(self):
        with patch.dict(os.environ, {"COMPOSE_PROJECT_NAME": "shop"}):
            self.assertRegex(container_flags("version", self._folder("app", "name: other\n"))[1], "^shop-composer-")

    def test_a_helper_of_an_image_compose_built_is_not_the_stacks(self):
        # Such an image has Compose's labels, and Docker hands them on: `check --fix` could remove the helper.
        flags = container_flags("image-check", self._folder("app", None))
        labels = [flags[index + 1] for index, flag in enumerate(flags) if flag == "--label"]
        self.assertEqual(labels, ["com.docker.compose.project=", "com.docker.compose.service="])

    def test_every_container_the_code_starts_has_one(self):
        nameless = []
        for path in sorted((REPO / "composer").rglob("*.py")):
            source = path.read_text(encoding="utf-8")
            for node in ast.walk(ast.parse(source)):
                if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    continue
                body = ast.get_source_segment(source, node)
                # `docker compose run` names its container by itself.
                if re.search(r'"docker",\s*"(?:run|create)"|\["run", "--rm", "--pull"', body) and "container_flags(" not in body:
                    nameless.append(f"{path.relative_to(REPO)}: {node.name}")
        self.assertEqual(nameless, [])


FAKE_DOCKER = '#!/bin/sh\n[ "$1" = run ] && printf "%s\\n" "$@" > "$DOCKER_ARGS_FILE"\nexit 0\n'


@unittest.skipIf(os.name == "nt", "Bash wrapper test")
class BashWrapperNameTests(_Folders):
    def test_commands_started_together_have_different_names(self):
        # bash 3.2 gave two of them the same $RANDOM, and Docker refuses the second.
        text = (REPO / "start.sh").read_text(encoding="utf-8")
        name = text[text.index("composer_container_name() {"):]
        script = "composer_project=app\n" + name[:name.index("\n}\n") + 3] + "composer_container_name check\n"
        started = [subprocess.Popen(["bash", "-c", script], stdout=subprocess.PIPE, text=True) for _ in range(60)]
        names = [process.communicate()[0] for process in started]
        self.assertGreater(len(set(names)), 58, names)

    def test_the_projects_name_in_the_secrets_file_wins_as_in_compose(self):
        self.assertRegex(self._name("app", "name: other\n", ["check"], "A=b\nCOMPOSE_PROJECT_NAME=shop\n"), "^shop-composer-check-")

    def _name(self, folder, compose, argv, secrets=""):
        project = self._folder(folder, compose)
        if secrets:
            (project / ".env").write_text(secrets, encoding="utf-8")
        shutil.copy2(REPO / "start.sh", project / "start.sh")
        tools = project.parent / "bin"
        tools.mkdir()
        (tools / "docker").write_text(FAKE_DOCKER)
        (tools / "docker").chmod(0o755)
        seen = project.parent / "args"
        env = {key: value for key, value in os.environ.items() if not key.startswith("COMPOSER_")}
        env.update(PATH=f"{tools}:{env.get('PATH', '')}", DOCKER_ARGS_FILE=str(seen))
        result = subprocess.run(["bash", "start.sh", *argv], cwd=project, env=env, capture_output=True, text=True, check=False)
        self.assertEqual(result.returncode, 0, result.stderr)
        words = seen.read_text().splitlines()
        return words[words.index("--name") + 1]

    def test_the_name_is_the_one_the_code_would_give(self):
        for folder, compose, project in PROJECTS:
            with self.subTest(folder=folder, compose=compose):
                self.assertRegex(self._name(folder, compose, ["check"]), "^" + re.escape(project) + "composer-check-[0-9a-f]{6}$")

    def test_only_a_command_composer_knows_is_in_the_name(self):
        for argv, word in COMMANDS:
            with self.subTest(argv=argv):
                self.assertRegex(self._name("app", None, argv), f"^app-composer-{word}-[0-9a-f]{{6}}$")


@unittest.skipUnless(shutil.which("pwsh"), "PowerShell is not installed")
class PowerShellWrapperNameTests(BashWrapperNameTests):
    def _name(self, folder, compose, argv, secrets=""):
        project = self._folder(folder, compose)
        if secrets:
            (project / ".env").write_text(secrets, encoding="utf-8")
        # Up to the refresh: what starts a container needs a Windows path.
        script = (REPO / "start.ps1").read_text(encoding="utf-8").split("# The deployer can only be refreshed here", 1)[0]
        (project / "names.ps1").write_text(script + "\nGet-ComposerContainerName (Get-ComposerCommandWord @($args))\n", encoding="utf-8")
        tools = project.parent / "bin"
        tools.mkdir()
        (tools / "docker").write_text(FAKE_DOCKER)
        (tools / "docker").chmod(0o755)
        result = subprocess.run(["pwsh", "-NoProfile", "-File", str(project / "names.ps1"), *argv], cwd=project,
                                env={**os.environ, "PATH": f"{tools}:{os.environ.get('PATH', '')}"}, capture_output=True, text=True, check=False)
        self.assertEqual(result.returncode, 0, result.stderr)
        return result.stdout.strip()


class WrapperTests(unittest.TestCase):
    def test_the_ending_does_not_come_from_the_clock(self):
        # Too rare for the test above to catch each time: about one in 300 started together.
        self.assertIn("/dev/urandom", (REPO / "start.sh").read_text(encoding="utf-8"))
        self.assertIn("NewGuid()", (REPO / "start.ps1").read_text(encoding="utf-8"))

    def test_every_container_a_wrapper_starts_has_a_name(self):
        for wrapper, start in (("start.sh", r"^ *docker run .*"), ("start.ps1", r'.*(?:= docker run |@\("run").*')):
            lines = re.findall(start, (REPO / wrapper).read_text(encoding="utf-8"), re.MULTILINE)
            self.assertEqual(len(lines), 3, lines)
            for line in lines:
                self.assertIn("--name", line)


if __name__ == "__main__":
    unittest.main()
