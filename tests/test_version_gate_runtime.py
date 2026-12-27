"""The version gate and a DjangoLux deployment's own runtime release.

The gate blocks a target image older than the active version because old code
against a forward-migrated schema cannot be undone. A DjangoLux deployment
carries its active release on the runtime volume, so an image baking an older
version does not by itself downgrade anything — `dlux_image_gate` says which
case this is. Anything that cannot answer must keep blocking.
"""
import json
import unittest
from typing import List, Optional, Tuple

from composer.version_gate import VersionGateMixin


class _Gate(VersionGateMixin):
    def __init__(self, *, verdict=None, exec_ok=True, force=False, label="1.8.6", enabled=True):
        self.active_version_file = "/opt/dlux-runtime/state/active.json" if enabled else None
        self.active_version_key = "version"
        self.version_label = "org.demo.dlux_baked_version"
        self.force = force
        self.runtime_gate_service = None
        self.gate_runtime_verdict = None
        self.gate_images: List[str] = []
        self.gate_target_version: Optional[str] = None
        self.gate_active_version: Optional[str] = None
        self._label = label
        self._verdict = verdict
        self._exec_ok = exec_ok
        self.exec_calls: List[List[str]] = []

    # --- seams the mixin calls out through -------------------------------
    def read_active_version(self):
        return "1.8.11"

    def compose_config_images(self):
        return ["registry.example/demo:latest"]

    def image_label_version(self, image):
        return self._label

    def run_docker_compose(self, args, timeout=None) -> Tuple[bool, str, str]:
        self.exec_calls.append(list(args))
        if not self._exec_ok:
            return False, "", "no such service"
        if self._verdict is None:
            return True, "not json at all", ""
        return True, "Some compose noise\n" + json.dumps(self._verdict), ""


class RuntimeVerdictGateTests(unittest.TestCase):
    def test_a_keep_verdict_lets_an_older_image_through(self):
        gate = _Gate(verdict={"verdict": "keep", "reason": "The active release stays."})
        ok, message = gate.preflight_version_gate()
        self.assertTrue(ok)
        self.assertIn("keeps its active release", message)
        self.assertIn("The active release stays.", message)
        self.assertEqual(gate.gate_runtime_verdict, "keep")

    def test_an_abort_verdict_still_blocks_and_explains(self):
        gate = _Gate(verdict={"verdict": "abort", "reason": "Needs the v1.2.7 image."})
        ok, message = gate.preflight_version_gate()
        self.assertFalse(ok)
        self.assertIn("OLDER than the active", message)
        self.assertIn("Needs the v1.2.7 image.", message)

    def test_a_deployment_that_cannot_answer_still_blocks(self):
        # No such command / service down: the gate must not fail open.
        gate = _Gate(exec_ok=False)
        ok, message = gate.preflight_version_gate()
        self.assertFalse(ok)
        self.assertIn("--force to override", message)
        self.assertIsNone(gate.gate_runtime_verdict)

    def test_unparseable_output_still_blocks(self):
        gate = _Gate(verdict=None)
        self.assertFalse(gate.preflight_version_gate()[0])

    def test_force_still_wins_without_asking(self):
        gate = _Gate(force=True)
        ok, message = gate.preflight_version_gate()
        self.assertTrue(ok)
        self.assertIn("--force", message)
        self.assertEqual(gate.exec_calls, [], "force must not need the verdict")

    def test_the_verdict_is_asked_of_the_configured_service(self):
        gate = _Gate(verdict={"verdict": "keep"})
        gate.runtime_gate_service = "celery"
        gate.preflight_version_gate()
        self.assertEqual(len(gate.exec_calls), 1)
        argv = gate.exec_calls[0]
        self.assertEqual(argv[:3], ["exec", "-T", "celery"])
        self.assertIn("dlux_image_gate", argv)
        self.assertEqual(argv[-2:], ["--baked-dlux-version", "1.8.6"])

    def test_web_is_the_default_service(self):
        gate = _Gate(verdict={"verdict": "keep"})
        gate.preflight_version_gate()
        self.assertEqual(gate.exec_calls[0][:3], ["exec", "-T", "web"])


class MissingLabelGateTests(unittest.TestCase):
    """A target image without a readable version label used to pass with a note:
    the gate failed open on exactly the image it could not judge."""

    def test_a_missing_label_blocks(self):
        gate = _Gate(label=None)
        ok, message = gate.preflight_version_gate()
        self.assertFalse(ok)
        self.assertIn("org.demo.dlux_baked_version", message)
        self.assertIn("registry.example/demo:latest", message)
        self.assertIn("--force", message)
        self.assertEqual(gate.exec_calls, [])

    def test_an_unparseable_label_blocks(self):
        ok, _message = _Gate(label="latest").preflight_version_gate()
        self.assertFalse(ok)

    def test_force_is_the_deliberate_override(self):
        ok, message = _Gate(label=None, force=True).preflight_version_gate()
        self.assertTrue(ok)
        self.assertIn("without a version check", message)

    def test_an_unconfigured_gate_still_passes(self):
        self.assertEqual(_Gate(label=None, enabled=False).preflight_version_gate(), (True, ""))

    def test_a_newer_labelled_image_passes(self):
        self.assertEqual(_Gate(label="1.9.0").preflight_version_gate(), (True, ""))


class _NoActiveFileGate(_Gate):
    """No active.json: the gate has to find the active version elsewhere."""

    def __init__(self, *, running_label="1.8.11", containers=("c0ffee",), ps_ok=True,
                 file_present=False, **kwargs):
        super().__init__(**kwargs)
        self._running_label = running_label
        self._containers = list(containers)
        self._ps_ok = ps_ok
        self._file_present = file_present
        self.commands: List[List[str]] = []

    def read_active_version(self):
        return None

    def active_version_file_present(self):
        return self._file_present

    def run_docker_compose(self, args, timeout=None):
        if args[:1] == ["ps"]:
            self.commands.append(list(args))
            return self._ps_ok, "\n".join(self._containers), ""
        return super().run_docker_compose(args, timeout)

    def run_command(self, cmd, timeout=None):
        self.commands.append(list(cmd))
        return True, "sha256:running\n", ""

    def image_label_version(self, image):
        return self._running_label if image == "sha256:running" else self._label


class MissingActiveVersionTests(unittest.TestCase):
    """Without active.json the gate passed with "proceeding without a version
    check", so a stack that never had an inline update had no downgrade guard.
    DjangoLux reads a missing active.json as "running the baked release", so the
    running app image's label is the active version."""

    def test_an_older_target_than_the_running_image_blocks(self):
        gate = _NoActiveFileGate(running_label="1.8.11", label="1.8.6", exec_ok=False)
        ok, message = gate.preflight_version_gate()
        self.assertFalse(ok)
        self.assertIn("OLDER than the active deployment version 1.8.11 (from the running app image)", message)
        self.assertEqual(gate.gate_active_version, "1.8.11")
        self.assertEqual(gate.commands[0], ["ps", "--all", "-q", "web"])
        self.assertEqual(gate.commands[1][:3], ["docker", "inspect", "--format"])

    def test_a_newer_target_passes(self):
        self.assertEqual(_NoActiveFileGate(running_label="1.8.6", label="1.9.0").preflight_version_gate(),
                         (True, ""))

    def test_an_unlabelled_running_image_blocks(self):
        ok, message = _NoActiveFileGate(running_label=None, label="1.9.0").preflight_version_gate()
        self.assertFalse(ok)
        self.assertIn("running app image has no readable version label", message)

    def test_a_first_deploy_has_nothing_to_downgrade(self):
        ok, message = _NoActiveFileGate(containers=(), label="1.9.0").preflight_version_gate()
        self.assertTrue(ok)
        self.assertIn("nothing is deployed yet", message)

    def test_a_failed_ps_is_not_a_first_deploy(self):
        ok, _message = _NoActiveFileGate(ps_ok=False, containers=(), label="1.9.0").preflight_version_gate()
        self.assertFalse(ok)

    def test_an_unreadable_active_file_blocks(self):
        gate = _NoActiveFileGate(file_present=True, label="1.9.0")
        ok, message = gate.preflight_version_gate()
        self.assertFalse(ok)
        self.assertIn("is unreadable", message)
        self.assertEqual(gate.commands, [], "a present file is never second-guessed")

    def test_force_overrides_an_unknown_active_version(self):
        ok, message = _NoActiveFileGate(running_label=None, label="1.9.0", force=True).preflight_version_gate()
        self.assertTrue(ok)
        self.assertIn("--force", message)


if __name__ == "__main__":
    unittest.main()


class _StackGate(_Gate):
    def __init__(self, labels, **kwargs):
        super().__init__(**kwargs)
        self._labels = labels

    def image_labels(self, image):
        return dict(self._labels)


def _manifest_label(baked):
    return json.dumps({"schema_version": 1, "version": "0.14.0", "baked_dlux_version": baked})


class StackGateTests(unittest.TestCase):
    """A card image update across a stack-layout change (a live server, 2026-11-26).

    A 1.15 app on a schema-4 stack took the 1.16 image; its updater runs only in
    `worker`, which that stack lacked, so the maintenance flag stayed up.
    """

    def _run(self, labels, deployed, **kwargs):
        from unittest import mock

        gate = _StackGate(labels, label="1.16.0", **kwargs)
        with mock.patch("composer.stack_schema.deployment_schema", return_value=deployed):
            return gate, gate.preflight_version_gate()

    def test_a_labelled_image_needing_more_is_refused(self):
        gate, (ok, message) = self._run({"org.dlux.stack-schema": "5"}, 4)
        self.assertFalse(ok)
        self.assertIn(
            "This image needs stack schema 5; this deployment's stack files are schema 4. "
            "Run ./start.sh check --fix on the server first, then update.",
            message,
        )
        self.assertIn("--force", message)
        self.assertEqual(gate.gate_stack_schema, {"image": "registry.example/demo:latest", "required": 5, "deployed": 4})
        self.assertEqual(gate.exec_calls, [], "refused before the version gate asks the deployment anything")

    def test_an_unlabelled_image_falls_back_to_its_baked_djangolux(self):
        _gate, (ok, message) = self._run({"org.dlux.project.release-manifest": _manifest_label("1.16.0b1")}, 4)
        self.assertFalse(ok)
        self.assertIn("needs stack schema 5", message)

    def test_a_plain_version_label_is_not_read_as_djangolux(self):
        # The database image carries an OCI version (16.4), not a DjangoLux one.
        _gate, (ok, _message) = self._run({"org.opencontainers.image.version": "16.4"}, 4, enabled=False)
        self.assertTrue(ok)

    def test_a_current_stack_passes_to_the_version_gate(self):
        _gate, (ok, _message) = self._run({"org.dlux.stack-schema": "5"}, 5, enabled=False)
        self.assertTrue(ok)

    def test_an_unstamped_stack_is_not_gated(self):
        _gate, (ok, _message) = self._run({"org.dlux.stack-schema": "5"}, None, enabled=False)
        self.assertTrue(ok)

    def test_force_overrides_it(self):
        _gate, (ok, _message) = self._run({"org.dlux.stack-schema": "5"}, 4, force=True, enabled=False)
        self.assertTrue(ok)

    def test_an_old_image_on_an_old_stack_passes(self):
        _gate, (ok, _message) = self._run({"org.dlux.project.release-manifest": _manifest_label("1.15.5")}, 4, enabled=False)
        self.assertTrue(ok)

    def test_what_the_image_states_beats_its_label_and_the_label_counts_when_it_cannot_be_asked(self):
        # The Updates card offers an image by the floor of the DjangoLux it names; the gate has the last word.
        labels = {"org.dlux.stack-schema": "6", "org.dlux.project.release-manifest": _manifest_label("1.21.0")}
        for answer, needed in (((True, '{"version": "1.21.0", "stack_schema": ">=5"}', ""), 5),
                               ((True, '{"version": "1.21.0", "stack_schema": ">=7"}', ""), 7),
                               ((False, "", "timed out"), 6)):
            gate = _StackGate(labels, label="1.21.0")
            gate.run_command = lambda command, timeout=None, answer=answer: answer
            with self.subTest(needed=needed):
                self.assertEqual(gate.image_stack_schema("registry.example/demo:latest"), needed)

    def test_the_floor_table_matches_djangolux(self):
        from composer.version_gate import STACK_SCHEMA_FLOORS

        self.assertEqual(STACK_SCHEMA_FLOORS, (((1, 16, 0), 5),))

    def test_the_launcher_reads_labels_through_the_downgrade_guard(self):
        # One `image_labels` on the deploy class: a second one shadowed the
        # downgrade guard's and broke its pull-to-read path.
        from composer.downgrade_guard import DowngradeGuardMixin
        from composer.launcher import DockerComposeLauncher

        self.assertIs(DockerComposeLauncher.image_labels, DowngradeGuardMixin.image_labels)
        self.assertFalse(hasattr(VersionGateMixin, "image_labels"))


_E3B_COMPOSE = """\
x-environment: &env
  DLUX_STACK_SCHEMA: "3"
services:
  web:
    image: registry.example/app:latest
    environment: *env
  composer-agent:
    image: debeski/composer:latest
  composer-executor:
    image: debeski/composer:latest
"""
_SCHEMA_5_IMAGE = {
    "org.dlux.stack-schema": "5",
    "org.opencontainers.image.version": "1.17.1",
}
_RESIDENT_ENV = {
    "COMPOSER_ACTIVE_VERSION_FILE": "/opt/dlux-runtime/state/active.json",
    "COMPOSER_ACTIVE_VERSION_KEY": "version",
}


class StackGateDeployPathTests(unittest.TestCase):
    """Owner, 2026-12-01 (option A): refuse card and agent deploys, warn the shell.

    The E3b shape: schema-3 files, a running DjangoLux 1.11.0 that `check --fix`
    cannot step forward, and an image labelled schema 5. The operator's way out
    is to deploy the image from the shell first, so that path must not loop.
    """

    def setUp(self):
        import os
        import tempfile

        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        cwd = os.getcwd()
        os.chdir(self.tmp.name)
        self.addCleanup(os.chdir, cwd)
        with open("compose.yml", "w", encoding="utf-8") as handle:
            handle.write(_E3B_COMPOSE)

    def _launcher(self, env, configure):
        import os
        from unittest import mock

        from composer.launcher import DockerComposeLauncher

        clean = {key: value for key, value in os.environ.items() if not key.startswith("COMPOSER_")}
        with mock.patch.dict(os.environ, {**clean, **env}, clear=True):
            launcher = DockerComposeLauncher()
            configure(launcher)
        launcher.compose_config_images = lambda: ["registry.example/app:latest"]
        launcher.image_labels = lambda image: dict(_SCHEMA_5_IMAGE)
        launcher.read_active_version = lambda: "1.11.0"
        launcher.run_docker_compose = lambda args, timeout=None: (False, "", "no exec here")
        return launcher

    def test_the_card_image_update_is_refused(self):
        # watcher.WatchRuntime runs `composer update` in composer-executor.
        launcher = self._launcher(_RESIDENT_ENV, lambda l: l.configure_update([]))
        ok, message = launcher.preflight_version_gate()
        self.assertFalse(ok)
        self.assertIn("This image needs stack schema 5; this deployment's stack files are schema 3.", message)
        self.assertEqual(launcher.gate_stack_schema["required"], 5)

    def test_the_cards_recovery_deploy_is_refused(self):
        import os
        from unittest import mock

        from composer import executor_ops

        captured = {}

        def run(argv, env):
            captured.update(argv=argv, env=env)
            return 0, ""

        with mock.patch.dict(os.environ, _RESIDENT_ENV), mock.patch.object(executor_ops.child_process, "_run", run):
            executor_ops._run_recovery("op-1", False)
        self.assertEqual(captured["argv"][-1], "update")
        self.assertEqual(captured["env"]["COMPOSER_OPERATION_ID"], "op-1")
        env = {key: value for key, value in captured["env"].items() if key.startswith("COMPOSER_")}
        launcher = self._launcher(env, lambda l: l.configure_update(captured["argv"][3:]))
        self.assertFalse(launcher.preflight_version_gate()[0])

    def test_a_shell_deploy_warns_and_proceeds(self):
        launcher = self._launcher({}, lambda l: l.configure_update([]))
        ok, _message = launcher.preflight_version_gate()
        self.assertTrue(ok, "the E3b way out (deploy the image, then check --fix) must not loop")
        self.assertEqual(len(launcher.deploy_warnings), 1)
        self.assertIn("Run ./start.sh check --fix on the server first", launcher.deploy_warnings[0])

    def test_force_silences_the_card_refusal(self):
        launcher = self._launcher(_RESIDENT_ENV, lambda l: l.configure_update(["--force"]))
        launcher.read_active_version = lambda: None
        self.assertTrue(launcher.preflight_stack_gate()[0])

    def test_agent_update_is_never_stack_gated(self):
        # A newer Composer is often the first step out of an old stack.
        launcher = self._launcher(_RESIDENT_ENV, lambda l: l.configure_agent_update([]))
        self.assertEqual(launcher.preflight_stack_gate(), (True, ""))
        self.assertIsNone(launcher.gate_stack_schema)
        self.assertFalse(getattr(launcher, "deploy_warnings", None))


class ComposerFloorTests(unittest.TestCase):
    """An app image whose DjangoLux needs a newer Composer, as inline updates already check."""

    setUp = StackGateDeployPathTests.setUp

    def _gate(self, answer, env=_RESIDENT_ENV, argv=(), running="1.12.7"):
        from unittest import mock

        launcher = StackGateDeployPathTests._launcher(self, env, lambda l: l.configure_update(list(argv)))
        launcher.image_labels = lambda image: {}
        launcher.read_active_version = lambda: None
        launcher.app_image_target = lambda: ("registry.example/app:latest", ["web"])
        launcher.asked = []

        def run(command, timeout=None, **_kwargs):
            launcher.asked.append(command)
            return answer

        launcher.run_command = run
        with mock.patch("composer.version.read_composer_version", return_value=running):
            return launcher, launcher.preflight_stack_gate()

    NEEDS = (True, 'noise\n{"version": "1.19.0", "composer": ">=1.13.0"}\n', "")

    def test_the_card_is_refused_below_the_floor(self):
        launcher, (ok, message) = self._gate(self.NEEDS)
        self.assertFalse(ok)
        self.assertIn("its DjangoLux 1.19.0 requires Composer >=1.13.0; this is Composer 1.12.7", message)
        self.assertEqual(launcher.gate_composer_floor["required"], ">=1.13.0")
        command = launcher.asked[-1]
        self.assertEqual(command[command.index("--network") + 1], "none")
        self.assertEqual(command[command.index("--pull") + 1], "never")
        self.assertNotIn("-v", command)

    def test_a_start_on_the_server_warns(self):
        launcher, (ok, _message) = self._gate(self.NEEDS, env={})
        self.assertTrue(ok)
        self.assertIn("./start.sh update self", launcher.deploy_warnings[0])

    def test_force_and_agent_update_pass(self):
        self.assertTrue(self._gate(self.NEEDS, argv=["--force"])[1][0])
        launcher = StackGateDeployPathTests._launcher(self, _RESIDENT_ENV, lambda l: l.configure_agent_update([]))
        self.assertEqual(launcher.composer_floor_finding(), "")

    def test_the_floor_met_or_not_said(self):
        for answer, running in ((self.NEEDS, "1.13.0"), (self.NEEDS, "1.14.2"), ((True, "{}", ""), "1.0.0"),
                                ((False, "", "no python"), "1.0.0"), ((True, "not json", ""), "1.0.0"), ((True, "[]", ""), "1.0.0")):
            with self.subTest(answer=answer, running=running):
                self.assertEqual(self._gate(answer, running=running)[1], (True, ""))

    def test_a_beta_does_not_meet_the_floor_of_its_release(self):
        self.assertFalse(self._gate(self.NEEDS, running="1.13.0b2")[1][0])

    def test_the_script_answers_with_and_without_djangolux(self):
        import json
        import subprocess
        import sys
        import tempfile
        from pathlib import Path

        from composer.version_gate import IMAGE_REQUIREMENTS_SCRIPT

        with tempfile.TemporaryDirectory() as folder:
            def ask():
                out = subprocess.run([sys.executable, "-c", IMAGE_REQUIREMENTS_SCRIPT], cwd=folder, capture_output=True, text=True)
                self.assertEqual(out.returncode, 0, out.stderr)
                return json.loads(out.stdout)

            package = Path(folder) / "dlux"
            package.mkdir()
            (package / "__init__.py").write_text("raise RuntimeError('never imported')\n", encoding="utf-8")
            self.assertEqual(ask(), {})
            (package / "release-manifest.json").write_text(
                '{"version": "1.19.0", "requires": {"services": {"composer": ">=1.13.0"}}}', encoding="utf-8")
            self.assertEqual(ask(), {"version": "1.19.0", "composer": ">=1.13.0", "stack_schema": None})


class PlainStartStackGateTests(unittest.TestCase):
    """A plain ``./start.sh`` gives the warning `update` gives (1.12.7).

    A pipeline's deploy, and a server whose new image is set by hand, start the
    new image without `update`; nothing said the stack files were too old for it.
    """

    setUp = StackGateDeployPathTests.setUp

    def _start(self, argv, *, env=None, labels=_SCHEMA_5_IMAGE, guard=(True, "")):
        import os
        from contextlib import redirect_stderr, redirect_stdout
        from io import StringIO
        from unittest import mock

        from composer.launcher import DockerComposeLauncher

        clean = {key: value for key, value in os.environ.items() if not key.startswith("COMPOSER_")}
        order = []
        with mock.patch.dict(os.environ, {**clean, **(env or {})}, clear=True), \
                mock.patch("sys.argv", ["composer", *argv]), \
                mock.patch("composer.launcher.routing.install_hangup_guard"), \
                redirect_stdout(StringIO()) as out, redirect_stderr(StringIO()):
            launcher = DockerComposeLauncher()
            launcher.services = ["web"]

            def discover_services(silent=False):
                launcher.service_state = {"web": "healthy"}
                return True

            def run(name, result):
                def stub(*args, **kwargs):
                    order.append(name)
                    return result
                return stub

            launcher.discover_services = discover_services
            launcher.compose_config_images = lambda: ["registry.example/app:latest"]
            launcher.image_labels = lambda image: dict(labels)
            launcher.downgrade_guard = run("guard", guard)
            launcher.launch_containers = run("up", (True, "", ""))
            for name, result in {
                "extract_config": None, "update_service_states": True, "resolve_secrets": (True, ""),
                "render": None, "write_status": None, "prepare_app_data": (True, ""),
                "record_deployed_release": None, "ensure_edge_proxy": ([], ""), "confirm_stable": (True, ""),
                "hold_unpinned_resident_pair": [], "hold_older_resident_tag": [], "pull_images": (True, "", ""),
                "monitor_health": (True, ""), "run_post_start_hooks": (True, ""), "ask_first_admin": None,
                "no_admin_notice": [],
            }.items():
                setattr(launcher, name, lambda *args, _result=result, **kwargs: _result)
            code = 0
            try:
                launcher.run()
            except SystemExit as exc:
                code = exc.code
        found = [w for w in getattr(launcher, "deploy_warnings", None) or [] if "Stack gate" in w]
        return code, found, order, out.getvalue()

    def test_a_plain_start_warns_and_proceeds(self):
        code, found, order, out = self._start([])
        self.assertEqual((code, order), (0, ["guard", "up"]))
        self.assertEqual(len(found), 1)
        self.assertIn("This image needs stack schema 5; this deployment's stack files are schema 3.", found[0])
        self.assertLess(out.index("Stack gate"), out.index("Environment ready"),
                        "said before `up` too, so a start that then fails still names it")

    def test_a_plain_start_is_never_refused(self):
        # A host whose secrets file wires the version gate was not stopped before.
        code, found, order, _out = self._start([], env=_RESIDENT_ENV)
        self.assertEqual((code, len(found), order), (0, 1, ["guard", "up"]))

    def test_update_says_it_once(self):
        code, found, _order, _out = self._start(["update"])
        self.assertEqual((code, len(found)), (0, 1))

    def test_a_current_stack_and_force_stay_silent(self):
        self.assertEqual(self._start([], labels={"org.dlux.stack-schema": "3"})[:2], (0, []))
        code, found, _order, out = self._start(["--force"])
        self.assertEqual((code, found), (0, []))
        self.assertNotIn("Stack gate", out)

    def test_development_and_build_runs_are_not_judged(self):
        # As for the downgrade guard: the image is about to be built from the source.
        with open("compose.dev.yml", "w", encoding="utf-8") as handle:
            handle.write("services:\n  web:\n    build: .\n")
        for argv in (["-b"], ["-d"]):
            self.assertEqual(self._start(argv)[1], [], argv)

    def test_a_refused_downgrade_says_only_that(self):
        code, found, order, _out = self._start([], guard=(False, "older"))
        self.assertEqual((code, found, order), (1, [], ["guard"]))
