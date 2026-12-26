import os
import pty
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path


@unittest.skipIf(os.name == "nt", "Bash wrapper test")
class WrapperSecretsTests(unittest.TestCase):
    def test_start_wrapper_passes_env_file_and_key_marker_without_values(self):
        repo_root = Path(__file__).resolve().parents[1]
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            project = root / "project"
            fake_bin = root / "bin"
            project.joinpath(".secrets").mkdir(parents=True)
            fake_bin.mkdir()
            shutil.copy2(repo_root / "start.sh", project / "start.sh")
            secret_path = project / ".secrets" / ".env"
            secret_path.write_text(
                "# deployment values\nPOSTGRES_PASSWORD=top-secret\nOPTIONAL_EMPTY=\n",
                encoding="utf-8",
            )
            args_path = root / "docker-args.txt"
            fake_docker = fake_bin / "docker"
            fake_docker.write_text(
                '#!/bin/sh\nprintf "%s\\n" "$@" > "$DOCKER_ARGS_FILE"\n',
                encoding="utf-8",
            )
            fake_docker.chmod(0o755)

            env = os.environ.copy()
            env["PATH"] = f"{fake_bin}:{env.get('PATH', '')}"
            env["DOCKER_ARGS_FILE"] = str(args_path)
            result = subprocess.run(
                ["bash", str(project / "start.sh"), "--version"],
                cwd=project,
                env=env,
                capture_output=True,
                text=True,
                check=False,
            )

            self.assertEqual(result.returncode, 0, result.stderr)
            args = args_path.read_text(encoding="utf-8").splitlines()
            env_file_index = args.index("--env-file")
            self.assertEqual(args[env_file_index + 1], str(secret_path))
            self.assertIn(
                "COMPOSER_INHERITED_SECRET_KEYS=POSTGRES_PASSWORD,OPTIONAL_EMPTY",
                args,
            )
            self.assertNotIn("top-secret", "\n".join(args))

    def test_self_update_pulls_before_starting_composer(self):
        repo_root = Path(__file__).resolve().parents[1]
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            project = root / "project"
            fake_bin = root / "bin"
            project.mkdir()
            fake_bin.mkdir()
            shutil.copy2(repo_root / "start.sh", project / "start.sh")
            calls_path = root / "docker-calls.txt"
            fake_docker = fake_bin / "docker"
            fake_docker.write_text(
                '#!/bin/sh\nprintf "%s\\n" "$*" >> "$DOCKER_CALLS_FILE"\n',
                encoding="utf-8",
            )
            fake_docker.chmod(0o755)

            env = os.environ.copy()
            env["PATH"] = f"{fake_bin}:{env.get('PATH', '')}"
            env["DOCKER_CALLS_FILE"] = str(calls_path)
            env["COMPOSER_SELF_IMAGE"] = "registry.example/composer:test"
            result = subprocess.run(
                ["bash", str(project / "start.sh"), "self", "update"],
                cwd=project,
                env=env,
                capture_output=True,
                text=True,
                check=False,
            )

            self.assertEqual(result.returncode, 0, result.stderr)
            calls = calls_path.read_text(encoding="utf-8").splitlines()
            self.assertIn("pull registry.example/composer:test", calls)
            self.assertNotIn("self update", "\n".join(calls))

    def _run_wrapper_capturing_docker_args(self, use_pty, extra_env=None):
        """Run start.sh against a fake docker and return the argv it received."""
        repo_root = Path(__file__).resolve().parents[1]
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            project = root / "project"
            fake_bin = root / "bin"
            project.mkdir()
            fake_bin.mkdir()
            shutil.copy2(repo_root / "start.sh", project / "start.sh")
            args_path = root / "docker-args.txt"
            fake_docker = fake_bin / "docker"
            fake_docker.write_text(
                '#!/bin/sh\n'
                'if [ "$1" = "image" ]; then exit 0; fi\n'
                'printf "%s\\n" "$@" > "$DOCKER_ARGS_FILE"\n',
                encoding="utf-8",
            )
            fake_docker.chmod(0o755)

            env = os.environ.copy()
            env["PATH"] = f"{fake_bin}:{env.get('PATH', '')}"
            env["DOCKER_ARGS_FILE"] = str(args_path)
            env.update(extra_env or {})

            argv = ["bash", str(project / "start.sh"), "--version"]
            if use_pty:
                controller, follower = pty.openpty()
                try:
                    subprocess.run(
                        argv,
                        cwd=project,
                        env=env,
                        stdin=follower,
                        stdout=follower,
                        stderr=follower,
                        check=True,
                    )
                finally:
                    os.close(follower)
                    os.close(controller)
            else:
                subprocess.run(
                    argv, cwd=project, env=env, capture_output=True, check=True
                )
            return args_path.read_text(encoding="utf-8").splitlines()

    def test_stdin_is_attached_without_a_terminal_so_piped_input_arrives(self):
        args = self._run_wrapper_capturing_docker_args(use_pty=False)
        self.assertIn("-i", args)
        self.assertNotIn("-t", args)
        self.assertNotIn("-it", args)

    def test_terminal_run_also_allocates_a_tty(self):
        args = self._run_wrapper_capturing_docker_args(use_pty=True)
        self.assertIn("-i", args)
        self.assertIn("-t", args)

    def test_the_settle_window_set_in_the_shell_reaches_composer(self):
        """S3 (1.11.0b1 live proof): `COMPOSER_HEALTH_SETTLE_SECONDS=0 ./start.sh` had no effect."""
        args = self._run_wrapper_capturing_docker_args(
            use_pty=False, extra_env={"COMPOSER_HEALTH_SETTLE_SECONDS": "0"}
        )
        forwarded = [args[i + 1] for i, arg in enumerate(args[:-1]) if arg == "-e"]
        self.assertIn("COMPOSER_HEALTH_SETTLE_SECONDS", forwarded)
        self.assertNotIn("COMPOSER_HEALTH_SETTLE_SECONDS=0", args, "forwarded by name, as set")

    def test_the_powershell_wrapper_forwards_the_settle_window_too(self):
        text = (Path(__file__).resolve().parents[1] / "start.ps1").read_text(encoding="utf-8")
        launch = text[text.index("$dockerArgs = @(\"run\")"):]
        self.assertIn('"-e", "COMPOSER_HEALTH_SETTLE_SECONDS"', launch[: launch.index("$composerSelfImage")])


FAKE_DOCKER = r"""#!/bin/sh
printf "%s\n" "$*" >> "$DOCKER_CALLS_FILE"
case "$1" in
  pull)
    if [ "$PULL_EXIT" != 0 ]; then exit "$PULL_EXIT"; fi
    if [ -n "$PULLED_ID" ]; then printf "%s" "$PULLED_ID" > "$DOCKER_IMAGE_ID_FILE"; fi
    ;;
  image)
    if [ -s "$DOCKER_IMAGE_ID_FILE" ]; then cat "$DOCKER_IMAGE_ID_FILE"; echo; fi
    ;;
  run)
    if [ "$3" = --name ] && [ "$5" = --entrypoint ]; then
      image="$7"
      if [ "$image" = "$COMPOSER_SELF_IMAGE" ]; then image="$(cat "$DOCKER_IMAGE_ID_FILE" 2>/dev/null)"; fi
      echo "v-$image"
    fi
    ;;
esac
"""


class DeployerRefreshCases:
    """Routing and reporting both wrappers share; subclasses say how to run one."""

    IMAGE = "registry.example/composer:test"
    WRAPPER = ""

    def _command(self, wrapper):
        raise NotImplementedError

    def _run(self, *argv, pull_exit=0, installed="", pulled=""):
        repo_root = Path(__file__).resolve().parents[1]
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            project = root / "project"
            fake_bin = root / "bin"
            project.mkdir()
            fake_bin.mkdir()
            shutil.copy2(repo_root / self.WRAPPER, project / self.WRAPPER)
            calls_path = root / "docker-calls.txt"
            image_id_path = root / "image-id"
            image_id_path.write_text(installed, encoding="utf-8")
            fake_docker = fake_bin / "docker"
            fake_docker.write_text(FAKE_DOCKER, encoding="utf-8")
            fake_docker.chmod(0o755)
            env = os.environ.copy()
            env["PATH"] = f"{fake_bin}:{env.get('PATH', '')}"
            env["DOCKER_CALLS_FILE"] = str(calls_path)
            env["DOCKER_IMAGE_ID_FILE"] = str(image_id_path)
            env["PULL_EXIT"] = str(pull_exit)
            env["PULLED_ID"] = pulled
            env["COMPOSER_SELF_IMAGE"] = self.IMAGE
            result = subprocess.run(
                [*self._command(project / self.WRAPPER), *argv],
                cwd=project, env=env, capture_output=True, text=True, check=False,
            )
            calls = calls_path.read_text(encoding="utf-8").splitlines() if calls_path.exists() else []
            return result, calls

    def _launches(self, calls):
        return [call for call in calls if call.startswith("run -i")]

    def test_update_self_refreshes_only_the_deployer(self):
        for argv in (
            ("update", "self"),
            ("update", "-d", "self"),
            ("update", "self", "--dev"),
            ("-d", "update", "self"),
            ("-f", "compose.prod.yml", "update", "self"),
            ("update", "self", "-f", "compose.prod.yml"),
            ("update", "--file=compose.prod.yml", "self"),
        ):
            with self.subTest(argv=argv):
                result, calls = self._run(*argv)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertIn(f"pull {self.IMAGE}", calls)
                self.assertFalse(self._launches(calls))

    def test_update_self_with_services_or_options_is_left_to_composer(self):
        for argv in (("update", "self", "web"), ("update", "self", "--force"), ("update", "self", "self")):
            with self.subTest(argv=argv):
                _result, calls = self._run(*argv)
                self.assertFalse([call for call in calls if call.startswith("pull")])

    def test_named_services_skip_the_deployer_refresh(self):
        for argv in (("update", "web", "celery"), ("update", "web", "self"), ("update", "--help")):
            with self.subTest(argv=argv):
                _result, calls = self._run(*argv)
                self.assertFalse([call for call in calls if call.startswith("pull")])

    def test_self_update_is_a_deprecated_alias(self):
        result, calls = self._run("self", "update")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("deprecated", result.stderr)
        self.assertIn(f"pull {self.IMAGE}", calls)
        self.assertFalse(self._launches(calls))

    def test_a_failed_update_self_pull_fails(self):
        result, _calls = self._run("update", "self", pull_exit=1)
        self.assertNotEqual(result.returncode, 0)

    def test_an_unchanged_image_is_up_to_date_and_read_once(self):
        result, calls = self._run("update", "self", installed="sha256:same", pulled="sha256:same")
        self.assertIn("Composer deployer is up to date (v-sha256:same).", result.stdout)
        self.assertEqual(len([call for call in calls if "--entrypoint cat" in call]), 1, calls)

    def test_a_rebuilt_tag_is_reported_by_image_not_version(self):
        result, _calls = self._run("update", "self", installed="sha256:old", pulled="sha256:new")
        self.assertIn("Composer deployer: v-sha256:old -> v-sha256:new", result.stdout)

    def test_a_first_install_reports_not_installed(self):
        result, _calls = self._run("update", "self", pulled="sha256:new")
        self.assertIn("Composer deployer: not installed -> v-sha256:new", result.stdout)


@unittest.skipIf(os.name == "nt", "Bash wrapper test")
class WrapperDeployerRefreshTests(DeployerRefreshCases, unittest.TestCase):
    WRAPPER = "start.sh"

    def _command(self, wrapper):
        return ["bash", str(wrapper)]

    def _launch_index(self, calls, command):
        launches = [i for i, call in enumerate(calls) if call.startswith("run -i") and f"{self.IMAGE} {command}" in call]
        return launches[0] if launches else None

    def test_unscoped_update_refreshes_the_deployer_before_the_stack(self):
        for argv in (("update",), ("-d", "update"), ("update", "-d", "--force")):
            with self.subTest(argv=argv):
                result, calls = self._run(*argv)
                self.assertEqual(result.returncode, 0, result.stderr)
                pull = calls.index(f"pull {self.IMAGE}")
                launch = self._launch_index(calls, "update") if argv[0] == "update" else self._launch_index(calls, "-d update")
                self.assertIsNotNone(launch, calls)
                self.assertLess(pull, launch)

    def test_skipped_refreshes_still_launch_composer(self):
        for argv in (("update", "web", "celery"), ("update", "self", "web")):
            with self.subTest(argv=argv):
                result, calls = self._run(*argv)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertIsNotNone(self._launch_index(calls, " ".join(argv)), calls)

    def test_a_failed_deployer_pull_still_updates_the_stack(self):
        result, calls = self._run("update", pull_exit=1)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("could not refresh the Composer deployer", result.stderr)
        self.assertIsNotNone(self._launch_index(calls, "update"))


# PowerShell 7 runs start.ps1 off Windows far enough to test its routing: the
# refresh happens before the Windows-only project path is resolved.
@unittest.skipIf(os.name == "nt", "the fake docker is a POSIX shell script")
@unittest.skipUnless(shutil.which("pwsh"), "pwsh is not installed")
class PowerShellDeployerRefreshTests(DeployerRefreshCases, unittest.TestCase):
    WRAPPER = "start.ps1"

    def _command(self, wrapper):
        return ["pwsh", "-NoProfile", "-NonInteractive", "-File", str(wrapper)]

    def test_unscoped_update_refreshes_the_deployer(self):
        for argv in (("update",), ("-d", "update"), ("update", "-d", "--force")):
            with self.subTest(argv=argv):
                _result, calls = self._run(*argv)
                self.assertIn(f"pull {self.IMAGE}", calls)


if __name__ == "__main__":
    unittest.main()
