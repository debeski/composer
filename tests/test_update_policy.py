"""DLUX_UPDATE_POLICY on the resident pair: the refusals and the compose mapping."""

import json
import os
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from composer import executor_ops, ops, stack_files, update_policy, update_policy_env
from composer.agent import ComposerAgent
from composer.checkup import CheckupMixin
from composer.watcher import WatchRuntime, run_watch

from tests import compose_model
from tests.test_agent import agent_args
from tests.test_watcher import watch_args

LINE = 'DLUX_UPDATE_POLICY: "${DLUX_UPDATE_POLICY:-all}"'


def policy(value):
    return patch.dict(os.environ, {"DLUX_UPDATE_POLICY": value})


class PolicyValueTests(unittest.TestCase):
    def test_empty_means_all_and_unknown_means_none(self):
        self.assertEqual(update_policy.normalize(""), ("all", True))
        self.assertEqual(update_policy.normalize(" NONE "), ("none", True))
        self.assertEqual(update_policy.normalize("off"), ("none", False))
        with patch.dict(os.environ, {}, clear=True):
            self.assertEqual(update_policy.current(), "all")

    def test_inline_allows_only_inline_updates(self):
        with policy("inline"):
            self.assertTrue(update_policy.allows(update_policy.INLINE_UPDATE))
            self.assertFalse(update_policy.allows(update_policy.IMAGE_UPDATE))
            self.assertFalse(update_policy.allows(update_policy.COMPOSER_UPDATE))


FIXTURE = json.loads((Path(__file__).parent / "fixtures" / "update_policy_cases.json").read_text(encoding="utf-8"))


def legacy_reading(value):
    """DjangoLux 1.17.0's and Composer 1.11's normalize: only all, inline and none exist."""
    text = str(value).strip().lower()
    return "all" if not text else text if text in ("all", "inline", "none") else "none"


class ContractTests(unittest.TestCase):
    """tests/fixtures/update_policy_cases.json: the cases DjangoLux's policy.py tests too."""

    def test_every_case(self):
        for case in FIXTURE["cases"]:
            with self.subTest(value=case["value"]):
                self.assertEqual(update_policy.normalize(case["value"]), (case["policy"], case["valid"]))
                self.assertEqual(sorted(update_policy.parse(case["value"])[0]), sorted(case["allows"]))
                with policy(case["value"]):
                    for kind in update_policy.PATHS:
                        self.assertEqual(update_policy.allows(kind), kind in case["allows"], kind)
                self.assertEqual(legacy_reading(case["value"]), case["legacy"])
                self.assertEqual(
                    update_policy.needs_path_lists(case["value"]),
                    case["valid"] and case["legacy"] != case["policy"],
                )

    def test_intersections(self):
        for case in FIXTURE["intersections"]:
            with self.subTest(case=case):
                self.assertEqual(update_policy.intersect(case["first"], case["second"]), case["policy"])
                self.assertEqual(update_policy.intersect(case["second"], case["first"]), case["policy"])

    def test_the_refusal_names_the_canonical_value(self):
        with policy("Composer, Image"):
            self.assertIn("DLUX_UPDATE_POLICY=image,composer", update_policy.refusal(update_policy.INLINE_UPDATE))

    def test_describe(self):
        self.assertEqual(update_policy.describe("all"), "every update path is allowed")
        self.assertEqual(
            update_policy.describe("image"),
            "application image updates only; inline DjangoLux updates and Composer updates are refused "
            "unless run from this shell",
        )


class ImageTriggerTests(unittest.TestCase):
    """A trigger web wrote is answered, never deployed, when the policy refuses it."""

    def _run(self, value):
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            args = watch_args(root)
            Path(args.trigger_file).write_text(json.dumps({"token": "t-1"}), encoding="utf-8")
            with policy(value), patch(
                "composer.watcher.availability.subprocess.run", return_value=SimpleNamespace(returncode=0),
            ) as child, patch("composer.watcher.WatchRuntime.maybe_check_package_availability"):
                code = run_watch(args)
            status = json.loads(Path(args.status_file).read_text(encoding="utf-8")) if Path(args.status_file).exists() else {}
            ack = json.loads(Path(f"{args.trigger_file}.ack").read_text(encoding="utf-8"))
            return code, child, status, ack

    def test_inline_refuses_the_image_update(self):
        code, child, status, ack = self._run("inline")
        self.assertEqual(code, update_policy.REFUSED_EXIT)
        child.assert_not_called()
        self.assertEqual(status["status"], "failed")
        self.assertIn("DLUX_UPDATE_POLICY=inline", status["error"])
        self.assertEqual(ack["token"], "t-1")

    def test_an_unknown_value_refuses_too(self):
        code, child, _status, _ack = self._run("sometimes")
        self.assertEqual(code, update_policy.REFUSED_EXIT)
        child.assert_not_called()

    def test_all_deploys(self):
        code, child, _status, _ack = self._run("all")
        self.assertEqual(code, 0)
        child.assert_called_once()

    def test_image_only_deploys(self):
        for value in ("image", "image,composer"):
            code, child, _status, _ack = self._run(value)
            self.assertEqual(code, 0, value)
            child.assert_called_once()


class PackageTriggerTests(unittest.TestCase):
    def _process(self, value, mode):
        with tempfile.TemporaryDirectory() as temp_dir:
            watch = WatchRuntime(watch_args(Path(temp_dir)))
            calls = []

            def runner(*args):
                calls.append(args)
                return 0, ""

            with policy(value), patch.object(watch, "maybe_check_package_availability"):
                code = watch.process_package({"token": "p-1", "payload": {"mode": mode}}, runner=runner)
            ack = json.loads(watch.package_ack.read_text(encoding="utf-8"))
            return code, calls, ack

    def test_none_refuses_an_inline_apply(self):
        code, calls, ack = self._process("none", "apply")
        self.assertEqual(code, update_policy.REFUSED_EXIT)
        self.assertEqual(calls, [])
        self.assertEqual(ack["token"], "p-1")

    def test_none_still_rolls_back(self):
        code, calls, _ack = self._process("none", "rollback")
        self.assertEqual(code, 0)
        self.assertEqual(len(calls), 1)

    def test_inline_applies(self):
        code, calls, _ack = self._process("inline", "apply")
        self.assertEqual(code, 0)
        self.assertEqual(len(calls), 1)

    def test_image_only_refuses_an_inline_apply_and_still_rolls_back(self):
        code, calls, _ack = self._process("image,composer", "apply")
        self.assertEqual(code, update_policy.REFUSED_EXIT)
        self.assertEqual(calls, [])
        code, calls, _ack = self._process("image", "rollback")
        self.assertEqual(code, 0)
        self.assertEqual(len(calls), 1)


class ComposerUpdateTests(unittest.TestCase):
    def test_the_agent_refuses_agent_update_before_asking_the_executor(self):
        with policy("inline"), patch("composer.ops.resident_composer._resident_update_status") as status, \
                patch("composer.executor_client.run_operation") as run:
            with self.assertRaisesRegex(ValueError, "DLUX_UPDATE_POLICY=inline"):
                ops._update_resident_pair(SimpleNamespace(), {"token": "o-1"})
        status.assert_not_called()
        run.assert_not_called()

    def test_the_agent_still_checks(self):
        self.assertIn("agent-check", ops.HANDLERS)
        with policy("none"), patch("composer.ops.resident_composer._resident_update_status",
                                   return_value={"checked": True, "update_available": False,
                                                 "version": "1.11.0", "published_version": "1.11.0",
                                                 "channel": "stable", "detail": ""}):
            with patch("composer.executor_client.executor_configured", return_value=True):
                result = ops._check_resident(SimpleNamespace())
        self.assertEqual(result["exit_code"], 0)


class ExecutorTests(unittest.TestCase):
    """The executor refuses on its own reading of the policy, whatever the agent asks."""

    def _handle(self, op, payload=None):
        return executor_ops.default_operation_handler({"operation_id": "e-1", "op": op, "payload": payload or {}})

    def test_inline_refuses_agent_update_and_recovery(self):
        with policy("inline"), patch.object(executor_ops.dispatch, "_run_agent_update") as agent_update, \
                patch.object(executor_ops.dispatch, "_run_recovery") as recovery:
            for op in ("agent_update", "recovery_deploy"):
                result = self._handle(op, {"token": "x"})
                self.assertEqual(result["state"], "rejected", op)
                self.assertIn("DLUX_UPDATE_POLICY=inline", result["detail"])
        agent_update.assert_not_called()
        recovery.assert_not_called()

    def test_none_refuses_a_package_apply_but_not_its_rollback(self):
        with policy("none"), patch.object(executor_ops.dispatch, "_run_dlux_package_apply") as apply, \
                patch.object(executor_ops.dispatch, "_run_dlux_package_rollback", return_value=(0, "")) as rollback:
            self.assertEqual(self._handle("dlux_package_apply", {"version": "1", "filename": "f", "sha256": "s"})["state"],
                             "rejected")
            self.assertEqual(self._handle("dlux_package_rollback")["state"], "succeeded")
        apply.assert_not_called()
        rollback.assert_called_once()

    def test_image_refuses_agent_update_and_runs_the_recovery_deploy(self):
        with policy("image"), patch.object(executor_ops.dispatch, "_run_agent_update") as agent_update, \
                patch.object(executor_ops.dispatch, "_run_recovery", return_value=(0, "")) as recovery:
            refused = self._handle("agent_update", {"token": "x"})
            self.assertEqual(refused["state"], "rejected")
            self.assertIn("DLUX_UPDATE_POLICY=image", refused["detail"])
            self.assertNotEqual(self._handle("recovery_deploy", {"token": "x"})["state"], "rejected")
        agent_update.assert_not_called()
        recovery.assert_called_once()

    def test_image_and_composer_runs_agent_update(self):
        with policy("image,composer"), patch.object(executor_ops.dispatch, "_run_agent_update", return_value=(0, "")) as run:
            self.assertNotEqual(self._handle("agent_update", {"token": "x"})["state"], "rejected")
        run.assert_called_once()

    def test_inline_applies_a_package(self):
        with policy("inline"), patch.object(executor_ops.dispatch, "_run_dlux_package_apply", return_value=(0, "")) as apply:
            self.assertEqual(self._handle("dlux_package_apply", {"version": "1"})["state"], "succeeded")
        apply.assert_called_once()


class AgentTests(unittest.TestCase):
    def test_a_control_link_recovery_deploy_is_refused(self):
        with policy("inline"):
            code, error = ComposerAgent._run_child(
                SimpleNamespace(), {"operation_id": "c-1", "action": "composer.recovery_deploy", "payload": {}},
            )
        self.assertEqual(code, update_policy.REFUSED_EXIT)
        self.assertIn("DLUX_UPDATE_POLICY=inline", error)

    def test_the_status_reports_the_enforced_policy(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            agent = ComposerAgent(agent_args(Path(temp_dir)))
            with policy("Inline"):
                agent.publish_agent_status(force=True)
            self.assertEqual(json.loads(agent.agent_status_path.read_text())["update_policy"], "inline")
            with policy("Composer, Image"):
                agent.publish_agent_status(force=True)
            self.assertEqual(json.loads(agent.agent_status_path.read_text())["update_policy"], "image,composer")


LEGACY = """name: demo

x-environment:
  &de
  DLUX_INLINE_UPDATES_ENABLED: "True"
  DLUX_UPDATE_CHECK_INTERVAL: "${DLUX_UPDATE_CHECK_INTERVAL:-86400}"

services:
  web:
    environment:
      <<: *de
  composer-executor:
    image: debeski/composer:latest
    environment:
      WEB_IMAGE: "demo:latest"
      COMPOSER_REGISTRY_HOST: "${COMPOSER_REGISTRY_HOST:-}"
      COMPOSER_EXECUTOR_SOCKET: "/run/composer-exec/composer-exec.sock"
  composer-agent:
    image: debeski/composer:latest
    environment:
      WEB_IMAGE: "demo:latest"
      COMPOSER_AGENT_STATE_DIR: "/var/lib/composer-agent"
"""


class ComposeMappingTests(unittest.TestCase):
    def test_the_transform_adds_one_line_per_block_and_is_idempotent(self):
        updated = update_policy_env.transform(LEGACY)
        self.assertIn(f'  DLUX_INLINE_UPDATES_ENABLED: "True"\n  {LINE}\n', updated, "the scaffold's shape")
        self.assertNotIn(f'      <<: *de\n      {LINE}\n', updated)
        self.assertIn(f'      COMPOSER_REGISTRY_HOST: "${{COMPOSER_REGISTRY_HOST:-}}"\n      {LINE}\n', updated)
        self.assertIn(f'      WEB_IMAGE: "demo:latest"\n      {LINE}\n', updated)
        self.assertEqual(updated.count(LINE), 3)
        self.assertEqual(update_policy_env.transform(updated), updated)

    def test_migrate_archives_the_original(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            (root / "compose.yml").write_text(LEGACY, encoding="utf-8")
            preview = update_policy_env.preview(root, ["compose.yml"])
            self.assertEqual(preview["files"], ["compose.yml"])
            self.assertEqual(preview["services"], ["web", "composer-agent", "composer-executor"])
            self.assertIn(f"+      {LINE}", preview["diff"])
            outcome = update_policy_env.migrate(root, ["compose.yml"], command_runner=compose_model.docker)
            self.assertTrue(outcome["applied"])
            self.assertEqual(outcome["services"], ["web", "composer-agent", "composer-executor"])
            self.assertEqual((root / "compose.yml").read_text(encoding="utf-8").count(LINE), 3)
            archived = Path(outcome["backup_root"]) / "update-policy" / "compose.yml"
            self.assertEqual(archived.read_text(encoding="utf-8"), LEGACY)
            self.assertEqual(update_policy_env.preview(root, ["compose.yml"])["files"], [])

    def test_a_list_at_its_key_s_own_indentation_is_read_and_extended(self):
        text = ("name: demo\nservices:\n  web:\n    image: app:1\n    environment:\n    # the app's own\n    - DEBUG=False\n"
                "    ports:\n    - \"80:80\"\n")
        passes = text.replace("    - DEBUG=False\n", "    - DEBUG=False\n    - DLUX_UPDATE_POLICY=${DLUX_UPDATE_POLICY:-all}\n")
        self.assertEqual(update_policy_env.transform(passes), passes)
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            (root / "compose.yml").write_text(text, encoding="utf-8")
            self.assertTrue(update_policy_env.migrate(root, ["compose.yml"], command_runner=compose_model.docker)["applied"])
            web = compose_model.resolve([str(root / "compose.yml")], {})["services"]["web"]
        self.assertEqual(sorted(web["environment"].items() if isinstance(web["environment"], dict) else web["environment"]),
                         [("DEBUG", "False"), ("DLUX_UPDATE_POLICY", "all")])

    def test_a_block_merged_the_scaffold_way_carries_it_for_every_merger(self):
        text = LEGACY.replace("services:\n", "services:\n  smtp-relay:\n    environment:\n      <<: *de\n"
                              "  worker:\n    environment:\n      <<: *de\n", 1)
        texts, added, left = update_policy_env._apply([text])
        self.assertEqual(texts[0].count(LINE), 3)
        self.assertEqual(added, ["web", "worker", "smtp-relay", "composer-agent", "composer-executor"])
        self.assertEqual(left, [])

    def test_missing_services_reads_the_resolved_model(self):
        model = {"services": {
            "web": {"environment": {"DLUX_UPDATE_POLICY": "all"}},
            "worker": {"environment": ["DLUX_UPDATE_POLICY=inline"]},
            "composer-agent": {"environment": {}},
            "db": {},
        }}
        self.assertEqual(update_policy_env.missing_services(model), ["composer-agent"])

    def test_celery_reads_it_only_on_a_stack_without_worker(self):
        self.assertEqual(update_policy_env.missing_services({"services": {"web": {}, "celery": {}}}),
                         ["web", "celery"])
        self.assertEqual(update_policy_env.missing_services({"services": {"worker": {}, "celery": {}}}),
                         ["worker"])


SHARED_WITH_DB = """name: trademarks

x-environment:
  # Database settings
  &de
  DLUX_STACK_SCHEMA: "4"
  POSTGRES_HOST: "db"
  DLUX_INLINE_UPDATES_ENABLED: "True"

services:
  db:
    image: postgres:17
    environment:
      <<: *de
  redis:
    image: redis:7
    environment: *de
  web:
    image: app
    environment:
      <<: *de
      DJANGO_SETTINGS_MODULE: "app.settings"
  celery:
    image: app
    environment: *de
  composer-executor:
    image: debeski/composer:latest
    environment:
      - "WEB_IMAGE=app"
  composer-agent:
    image: debeski/composer:latest

volumes:
  pgdata:
"""


def _block(text, service):
    return text[update_policy_env._block_span(text, service)[0]:update_policy_env._block_span(text, service)[1]]


class SharedBlockTests(unittest.TestCase):
    """Ledger E25: the line in x-environment recreated db, which merges it on older stacks."""

    def setUp(self):
        self.updated = update_policy_env.transform(SHARED_WITH_DB)

    def test_x_environment_and_the_services_that_do_not_read_it_are_unchanged(self):
        header = SHARED_WITH_DB.index("services:")
        self.assertEqual(self.updated[:self.updated.index("services:")], SHARED_WITH_DB[:header])
        for service in ("db", "redis"):
            self.assertEqual(_block(self.updated, service), _block(SHARED_WITH_DB, service))

    def test_each_reader_gains_it_in_its_own_environment(self):
        self.assertIn(f"    environment:\n      <<: *de\n      {LINE}\n      DJANGO_SETTINGS_MODULE",
                      _block(self.updated, "web"))
        self.assertIn(f"    environment:\n      <<: *de\n      {LINE}\n", _block(self.updated, "celery"))
        self.assertIn('      - "DLUX_UPDATE_POLICY=${DLUX_UPDATE_POLICY:-all}"\n      - "WEB_IMAGE=app"',
                      _block(self.updated, "composer-executor"))
        self.assertEqual(_block(self.updated, "composer-agent"), _block(SHARED_WITH_DB, "composer-agent"))
        self.assertEqual(update_policy_env.transform(self.updated), self.updated)

    def test_the_yaml_still_parses_and_only_readers_carry_the_key(self):
        import yaml

        services = yaml.safe_load(self.updated)["services"]
        self.assertNotIn("DLUX_UPDATE_POLICY", services["db"]["environment"])
        self.assertNotIn("DLUX_UPDATE_POLICY", services["redis"]["environment"])
        self.assertEqual(services["web"]["environment"]["DLUX_UPDATE_POLICY"], "${DLUX_UPDATE_POLICY:-all}")
        self.assertEqual(services["celery"]["environment"]["DLUX_UPDATE_POLICY"], "${DLUX_UPDATE_POLICY:-all}")
        self.assertEqual(services["web"]["environment"]["POSTGRES_HOST"], "db")
        self.assertIn("DLUX_UPDATE_POLICY=${DLUX_UPDATE_POLICY:-all}", services["composer-executor"]["environment"])

    def test_the_preview_names_the_changed_services_and_the_one_left_by_hand(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            (root / "compose.yml").write_text(SHARED_WITH_DB, encoding="utf-8")
            preview = update_policy_env.preview(root, ["compose.yml"])
        self.assertEqual(preview["services"], ["web", "celery", "composer-executor"])
        self.assertIn("composer-agent has no environment key", preview["note"])
        self.assertIn("no other service changes", preview["note"])

    def test_a_stack_fixed_by_1_12_0_is_not_churned(self):
        fixed = SHARED_WITH_DB.replace(
            '  DLUX_INLINE_UPDATES_ENABLED: "True"\n', f'  DLUX_INLINE_UPDATES_ENABLED: "True"\n  {LINE}\n'
        ).replace('      - "WEB_IMAGE=app"\n', f'      - "WEB_IMAGE=app"\n      - "DLUX_UPDATE_POLICY=all"\n').replace(
            "  composer-agent:\n    image: debeski/composer:latest\n",
            f"  composer-agent:\n    image: debeski/composer:latest\n    environment:\n      {LINE}\n",
        )
        self.assertEqual(update_policy_env.transform(fixed), fixed)

    def test_an_override_that_passes_it_counts_and_the_base_is_left_alone(self):
        override = "services:\n  web:\n    environment:\n      DLUX_UPDATE_POLICY: all\n"
        texts, added, left = update_policy_env._apply([SHARED_WITH_DB, override])
        self.assertNotIn("web", added)
        self.assertEqual(texts[1], override)


class CheckTests(unittest.TestCase):
    def _check(self, secrets, model, *, dlux=(1, 19, 0), resident="1.12.0b2"):
        stub = SimpleNamespace(
            _compose_env_with_secrets=lambda: secrets,
            compose_config_json=lambda: model,
            services=list(model.get("services", {})),
            _running_dlux_version=lambda: dlux,
            _resident_agent_version=lambda: resident,
        )
        stub._policy_path_list_readers = lambda: CheckupMixin._policy_path_list_readers(stub)
        return CheckupMixin._check_update_policy(stub)

    def test_where_a_pipeline_owns_the_files_an_unknown_value_is_corrected_in_its_settings(self):
        with patch("composer.stack_files.in_repository", return_value=True):
            result = self._check({"DLUX_UPDATE_POLICY": "sometimes"}, self.FULL)
        self.assertIn(stack_files.SETTINGS, result["fix"])
        self.assertNotIn("./start.sh", result["fix"])

    FULL = {"services": {name: {"environment": {"DLUX_UPDATE_POLICY": "x"}} for name in update_policy_env.READERS}}

    def test_reports_the_policy(self):
        result = self._check({"DLUX_UPDATE_POLICY": "inline"}, self.FULL)
        self.assertEqual(result["level"], "ok")
        self.assertIn("Update policy inline", result["message"])

    def test_the_default_is_all(self):
        self.assertIn("Update policy all", self._check({}, self.FULL)["message"])

    def test_a_missing_resident_mapping_warns_with_the_fix(self):
        model = {"services": {"web": {"environment": {"DLUX_UPDATE_POLICY": "x"}}, "composer-agent": {}}}
        result = self._check({"DLUX_UPDATE_POLICY": "none"}, model)
        self.assertEqual(result["level"], "warn")
        self.assertIn("composer-agent", result["message"])
        self.assertIn("cannot enforce", result["message"])
        self.assertIn("check --fix", result["fix"])

    def test_an_unknown_value_warns(self):
        result = self._check({"DLUX_UPDATE_POLICY": "maybe"}, self.FULL)
        self.assertEqual(result["level"], "warn")
        self.assertIn("counts as none", result["message"])
        self.assertIn("comma list of inline, image and composer", result["fix"])

    def test_an_image_only_policy_with_readers_that_know_it(self):
        result = self._check({"DLUX_UPDATE_POLICY": "image,composer"}, self.FULL)
        self.assertEqual(result["level"], "ok")
        self.assertIn("Update policy image,composer: application image updates and Composer updates only", result["message"])

    def test_the_1_11_values_never_ask_for_new_readers(self):
        result = self._check({"DLUX_UPDATE_POLICY": "inline"}, self.FULL, dlux=(1, 17, 0), resident="1.11.2")
        self.assertEqual(result["level"], "ok")

    def test_older_readers_read_a_list_as_none(self):
        result = self._check({"DLUX_UPDATE_POLICY": "image"}, self.FULL, dlux=(1, 17, 0), resident="1.12.0b1")
        self.assertEqual(result["level"], "warn")
        self.assertIn("DjangoLux 1.17.0; the resident pair (Composer 1.12.0b1) read image as none", result["message"])
        self.assertIn("agent update", result["fix"])

    def test_djangolux_1_18_is_still_older(self):
        """No 1.18 release reads a list: each takes it as none, which blocks the Updates card."""
        for running in ((1, 17, 2), (1, 18, 0), (1, 18, 9)):
            with self.subTest(running=running):
                result = self._check({"DLUX_UPDATE_POLICY": "image"}, self.FULL, dlux=running)
                self.assertEqual(result["level"], "warn")
                self.assertIn("DjangoLux 1.19.0 or later", result["fix"])

    def test_a_running_1_19_0_beta_is_new_enough(self):
        from composer.agent_installer import parse_dlux_version

        running = parse_dlux_version("1.19.0b1")
        self.assertIsNotNone(running)
        result = self._check({"DLUX_UPDATE_POLICY": "image,composer"}, self.FULL, dlux=running)
        self.assertEqual(result["level"], "ok")

    def test_a_full_list_is_all_here_but_none_for_an_older_reader(self):
        result = self._check({"DLUX_UPDATE_POLICY": "inline,image,composer"}, self.FULL, dlux=(1, 17, 0))
        self.assertEqual(result["level"], "warn")
        self.assertIn("Update policy all", result["message"])
        self.assertIn("read inline,image,composer as none", result["message"])

    def test_an_unreadable_version_counts_as_older(self):
        result = self._check({"DLUX_UPDATE_POLICY": "image"}, self.FULL, dlux=None, resident=None)
        self.assertEqual(result["level"], "warn")
        self.assertIn("DjangoLux (its version could not be read)", result["message"])
        self.assertIn("the resident pair (its version could not be read)", result["message"])

    def test_a_stack_without_the_pair_asks_only_djangolux(self):
        model = {"services": {"web": {"environment": {"DLUX_UPDATE_POLICY": "x"}}}}
        self.assertEqual(self._check({"DLUX_UPDATE_POLICY": "image"}, model, resident=None)["level"], "ok")


if __name__ == "__main__":
    unittest.main()
