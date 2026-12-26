import io
import json
import os
import socket
import stat
import tempfile
import threading
import unittest
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from composer.agent import ComposerAgent
from composer.agent_protocol import ProtocolError, redact_text, validate_command
from composer.agent_store import AgentStore
from composer.control_client import ControlPlaneClient, ControlPlaneError


def agent_args(root):
    return SimpleNamespace(
        control_url=None,
        enrollment_token=None,
        state_dir=str(root / "state"),
        bridge_dir=str(root / "bridge"),
        trigger_file=str(root / "image-update-request.json"),
        status_file=str(root / "deploy-status.json"),
        log_file=str(root / "deploy-log.txt"),
        interval=2,
        dev=False,
        file=None,
        check_image=[],
        check_interval=3600,
        availability_file=None,
        allow_http_localhost=False,
        once=True,
    )


def command(action="dlux.image_update", payload=None):
    return validate_command({
        "schema_version": 1,
        "operation_id": str(uuid.uuid4()),
        "action": action,
        "created_at": "2026-07-23T10:00:00+00:00",
        "deadline_at": "2099-07-23T10:00:00+00:00",
        "actor": {"id": "7", "display": "Fleet Admin"},
        "payload": payload or {},
    })


class AgentProtocolTests(unittest.TestCase):
    def test_shared_protocol_fixtures(self):
        fixtures = Path(__file__).parent / "fixtures" / "agent-protocol-v1"
        valid = json.loads((fixtures / "command.image_update.json").read_text(encoding="utf-8"))
        invalid = json.loads((fixtures / "invalid.command.shell.json").read_text(encoding="utf-8"))
        self.assertEqual(validate_command(valid)["payload"], {"backup_mode": "data"})
        with self.assertRaises(ProtocolError):
            validate_command(invalid)

    def test_rejects_unknown_actions_and_non_uuid_operations(self):
        with self.assertRaises(ProtocolError):
            validate_command({
                "schema_version": 1,
                "operation_id": "not-a-uuid",
                "action": "composer.purge",
            })

    def test_package_update_is_typed_and_bounded(self):
        """Inline dlux update: composer stages it, so the payload is validated here.

        `target_version` becomes a directory name under releases/, so it is
        pattern-checked rather than trusted.
        """
        value = command("dlux.package_update",
                        {"mode": "apply", "target_version": "1.8.0", "backup_mode": "full"})
        self.assertEqual(
            value["payload"],
            {"mode": "apply", "target_version": "1.8.0", "backup_mode": "full"},
        )
        # empty target means "latest eligible release"
        latest = command("dlux.package_update",
                         {"mode": "apply", "target_version": "", "backup_mode": "data"})
        self.assertEqual(latest["payload"]["target_version"], "")
        self.assertEqual(
            command("dlux.package_update",
                    {"mode": "rollback", "target_version": "", "backup_mode": "skip"})["payload"]["mode"],
            "rollback",
        )

    def test_package_update_rejects_bad_payloads(self):
        for payload in (
            {"mode": "delete", "target_version": "", "backup_mode": "data"},
            {"mode": "apply", "target_version": "../../etc/passwd", "backup_mode": "data"},
            {"mode": "apply", "target_version": "1.8.0/../..", "backup_mode": "data"},
            {"mode": "apply", "target_version": "1.8.0", "backup_mode": "nuke"},
            {"mode": "apply", "target_version": "1.8.0", "backup_mode": "data", "command": "id"},
            {"target_version": "1.8.0", "backup_mode": "data"},   # mode has no safe default
        ):
            with self.subTest(payload=payload):
                with self.assertRaises(ProtocolError):
                    command("dlux.package_update", payload)

    def test_package_update_omissions_fall_back_to_documented_defaults(self):
        """Omitting an optional field mirrors dlux.image_update: it defaults.

        `mode` is deliberately not in that set — there is no safe default between
        applying and rolling back, so an absent mode is rejected above.
        """
        value = command("dlux.package_update", {"mode": "apply"})

        self.assertEqual(value["payload"],
                         {"mode": "apply", "target_version": "", "backup_mode": "data"})

    def test_backup_create_is_typed_and_restore_is_rejected(self):
        value = command("dlux.backup.create", {"backup_mode": "full"})
        self.assertEqual(value["payload"], {"backup_mode": "full"})
        with self.assertRaises(ProtocolError):
            command("dlux.backup.restore", {})

    def test_rejects_unknown_fields_and_invalid_command_timestamps(self):
        with self.assertRaises(ProtocolError):
            command("dlux.image_update", {"backup_mode": "data", "command": "id"})
        value = {
            "schema_version": 1,
            "operation_id": str(uuid.uuid4()),
            "action": "composer.restart",
            "created_at": "not-a-date",
            "deadline_at": "2099-07-23T10:00:00+00:00",
            "actor": {},
            "payload": {},
        }
        with self.assertRaises(ProtocolError):
            validate_command(value)

    def test_redacts_inherited_values_and_sensitive_assignments(self):
        with patch.dict(
            os.environ,
            {"COMPOSER_INHERITED_SECRET_KEYS": "DB_PASSWORD", "DB_PASSWORD": "very-secret"},
            clear=True,
        ):
            value = redact_text("password=plain DB_PASSWORD=very-secret authorization: bearer-value")
        self.assertNotIn("plain", value)
        self.assertNotIn("very-secret", value)
        self.assertNotIn("bearer-value", value)
        self.assertIn("[REDACTED]", value)

    def test_redacts_full_bearer_authorization_value(self):
        value = redact_text("Authorization: Bearer actual-bearer-secret")
        self.assertNotIn("actual-bearer-secret", value)
        self.assertNotIn("Bearer", value)
        self.assertEqual(value, "Authorization: [REDACTED]")

    def test_control_url_requires_https_except_explicit_localhost(self):
        with self.assertRaises(ValueError):
            ControlPlaneClient("http://control.example.com")
        ControlPlaneClient("http://localhost:8000", allow_http_localhost=True)
        ControlPlaneClient("https://control.example.com")

    def test_a_broken_http_answer_is_a_control_plane_error(self):
        answers = {
            "cut short": b"HTTP/1.1 200 OK\r\nTransfer-Encoding: chunked\r\n\r\n40\r\n{\"a\"",
            "not HTTP": b"bad gateway\r\n\r\n",
        }
        for name, answer in answers.items():
            with self.subTest(name), socket.create_server(("127.0.0.1", 0)) as server:
                def serve():
                    connection, _address = server.accept()
                    with connection:
                        connection.recv(65536)
                        connection.sendall(answer)

                thread = threading.Thread(target=serve, daemon=True)
                thread.start()
                client = ControlPlaneClient(
                    f"http://127.0.0.1:{server.getsockname()[1]}", allow_http_localhost=True
                )
                with self.assertRaises(ControlPlaneError):
                    client.next_command({"agent_id": "agent-id", "secret": "agent-secret"}, wait_seconds=0)
                thread.join(timeout=5)

    def test_control_client_rejects_redirect_without_forwarding_credentials(self):
        received_headers = []

        class TargetHandler(BaseHTTPRequestHandler):
            def do_GET(self):
                received_headers.append(dict(self.headers))
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.end_headers()
                self.wfile.write(b"{}")

            def log_message(self, format, *args):
                return

        with ThreadingHTTPServer(("127.0.0.1", 0), TargetHandler) as target:
            target_thread = threading.Thread(target=target.serve_forever, daemon=True)
            target_thread.start()
            target_url = f"http://127.0.0.1:{target.server_port}/capture"

            class RedirectHandler(BaseHTTPRequestHandler):
                def do_GET(self):
                    self.send_response(302)
                    self.send_header("Location", target_url)
                    self.end_headers()

                def log_message(self, format, *args):
                    return

            with ThreadingHTTPServer(("127.0.0.1", 0), RedirectHandler) as redirect:
                redirect_thread = threading.Thread(
                    target=redirect.serve_forever, daemon=True
                )
                redirect_thread.start()
                client = ControlPlaneClient(
                    f"http://127.0.0.1:{redirect.server_port}",
                    allow_http_localhost=True,
                )
                with self.assertRaises(ControlPlaneError) as raised:
                    client.next_command(
                        {"agent_id": "agent-id", "secret": "agent-secret"}
                    )
                self.assertEqual(raised.exception.status, 302)
                self.assertEqual(received_headers, [])
                redirect.shutdown()
                redirect_thread.join()
            target.shutdown()
            target_thread.join()


class AgentStoreTests(unittest.TestCase):
    def test_credentials_are_private_and_commands_are_deduplicated(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            store = AgentStore(temp_dir)
            store.save_credentials("agent-id", "agent-secret")
            self.assertEqual(store.load_credentials()["agent_id"], "agent-id")
            mode = stat.S_IMODE(Path(store.db_path).stat().st_mode)
            self.assertEqual(mode, 0o600)

            store.stage_credentials("operation-id", "agent-id", "new-secret", "rotation-id")
            self.assertEqual(store.load_credentials()["secret"], "agent-secret")
            self.assertEqual(store.pending_credentials()["secret"], "new-secret")
            store.promote_pending_credentials()
            self.assertEqual(store.load_credentials()["secret"], "new-secret")
            self.assertIsNone(store.pending_credentials())

            value = command()
            self.assertTrue(store.enqueue_command(value))
            self.assertFalse(store.enqueue_command(value))
            store.transition(value["operation_id"], "accepted")
            store.transition(value["operation_id"], "running")
            outbox = store.pending_outbox()
            self.assertEqual([item["sequence"] for item in outbox], [1, 2])

    def test_pending_snapshots_coalesce_to_the_latest_value(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            store = AgentStore(temp_dir)
            store.queue_outbox("snapshot", {"versions": {"dlux": "1.5.5"}})
            store.queue_outbox("local_operation", {"state": "succeeded"})
            store.queue_outbox("snapshot", {"versions": {"dlux": "1.5.9"}})

            pending = store.pending_outbox()

            snapshots = [item for item in pending if item["kind"] == "snapshot"]
            self.assertEqual(len(snapshots), 1)
            self.assertEqual(snapshots[0]["body"]["versions"]["dlux"], "1.5.9")
            self.assertEqual(
                [item["kind"] for item in pending],
                ["local_operation", "snapshot"],
            )

    def test_store_startup_collapses_a_legacy_snapshot_backlog(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            store = AgentStore(temp_dir)
            with store.connection() as connection:
                connection.executemany(
                    "INSERT INTO outbox (kind, body, created_at) VALUES (?, ?, ?)",
                    (
                        ("snapshot", '{"versions":{"dlux":"1.5.5"}}', "old"),
                        ("event", '{"state":"running"}', "event"),
                        ("snapshot", '{"versions":{"dlux":"1.5.9"}}', "new"),
                    ),
                )

            reopened = AgentStore(temp_dir)
            pending = reopened.pending_outbox()

            snapshots = [item for item in pending if item["kind"] == "snapshot"]
            self.assertEqual(len(snapshots), 1)
            self.assertEqual(snapshots[0]["body"]["versions"]["dlux"], "1.5.9")
            self.assertEqual(
                [item["kind"] for item in pending],
                ["event", "snapshot"],
            )


class ComposerAgentTests(unittest.TestCase):
    def test_revoked_agent_can_reenroll_with_a_fresh_token(self):
        class Client:
            def enroll(self, token, capabilities):
                self.token = token
                return {"agent_id": "new-agent", "secret": "new-secret"}

        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            store = AgentStore(root / "state")
            store.save_credentials("old-agent", "old-secret")
            store.set_meta("control_url", "https://old-panel.test")
            store.set_meta("revoked", "2026-07-23T10:00:00+00:00")
            args = agent_args(root)
            args.control_url = "https://new-panel.test"
            args.enrollment_token = "fresh-token"
            agent = ComposerAgent(args)
            agent.client = Client()

            credentials = agent.ensure_enrolled()

            self.assertEqual(credentials, {"agent_id": "new-agent", "secret": "new-secret"})
            self.assertEqual(agent.store.load_credentials(), credentials)
            self.assertEqual(agent.store.get_meta("revoked"), "")
            self.assertEqual(
                agent.store.get_meta("control_url"), "https://new-panel.test"
            )

    def test_delivered_cancellation_is_honored_before_execution(self):
        class Client:
            def post_event(self, credentials, operation_id, event):
                raise ControlPlaneError("operation cancelled", status=409)

        with tempfile.TemporaryDirectory() as temp_dir:
            agent = ComposerAgent(agent_args(Path(temp_dir)))
            agent.client = Client()
            agent.store.save_credentials("agent-id", "agent-secret")
            value = command("composer.restart", {"service": "web"})
            agent.store.enqueue_command(value)
            agent.execute_received_command()
            with patch("composer.agent.remote_commands.subprocess.run") as run:
                agent.flush_outbox()
                agent.execute_received_command()
            run.assert_not_called()
            self.assertEqual(agent.store.command_state(value["operation_id"]), "cancelled")

    def test_unreachable_panel_backs_off_outbox_retries(self):
        class Client:
            attempts = 0
            down = True

            def put_capabilities(self, credentials, body):
                self.attempts += 1
                if self.down:
                    raise ControlPlaneError("Service Unavailable", status=503)

        with tempfile.TemporaryDirectory() as temp_dir:
            agent = ComposerAgent(agent_args(Path(temp_dir)))
            agent.client = client = Client()
            agent.store.save_credentials("agent-id", "agent-secret")
            agent.publish_capabilities()
            with patch("composer.agent.control_plane.random.random", return_value=0.0), \
                    patch("composer.agent.control_plane.time.monotonic") as clock:
                clock.return_value = 100.0
                agent.flush_outbox()
                agent.flush_outbox()
                self.assertEqual(client.attempts, 1)

                clock.return_value = 101.0
                agent.flush_outbox()
                self.assertEqual(client.attempts, 2)
                clock.return_value = 102.5
                agent.flush_outbox()
                self.assertEqual(client.attempts, 2)

                for _ in range(10):
                    clock.return_value += 61.0
                    agent.flush_outbox()
                self.assertEqual(agent._outbox_backoff, 60.0)

                client.down = False
                clock.return_value += 61.0
                agent.flush_outbox()
                self.assertEqual(agent.store.pending_outbox(), [])
                self.assertEqual(agent._outbox_backoff, 0.0)

    def test_capabilities_are_queued_once(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            agent = ComposerAgent(agent_args(Path(temp_dir)))
            agent.publish_capabilities()
            agent.publish_capabilities()
            queued = [item for item in agent.store.pending_outbox() if item["kind"] == "capabilities"]
            self.assertEqual(len(queued), 1)
            self.assertEqual(queued[0]["body"]["schema_version"], 1)
            self.assertIn("agent.rotate_credentials", queued[0]["body"]["capabilities"])

    def test_rotation_keeps_old_credential_until_confirmation_retries(self):
        class Client:
            attempts = 0

            def begin_rotation(self, credentials):
                return {"agent_id": credentials["agent_id"], "secret": "new-secret", "rotation_id": "rotation-id"}

            def confirm_rotation(self, credentials, rotation_id):
                self.attempts += 1
                if self.attempts == 1:
                    raise ControlPlaneError("offline")

        with tempfile.TemporaryDirectory() as temp_dir:
            agent = ComposerAgent(agent_args(Path(temp_dir)))
            agent.client = Client()
            agent.store.save_credentials("agent-id", "old-secret")
            value = command("agent.rotate_credentials")
            agent.store.enqueue_command(value)
            agent.execute_received_command()
            accepted = next(item for item in agent.store.pending_outbox() if item["body"].get("state") == "accepted")
            agent.store.acknowledge_outbox(accepted["id"])
            agent.execute_received_command()
            self.assertEqual(agent.store.load_credentials()["secret"], "old-secret")
            self.assertEqual(agent.store.command_state(value["operation_id"]), "running")
            agent.process_pending_rotation()
            self.assertEqual(agent.store.load_credentials()["secret"], "new-secret")
            self.assertEqual(agent.store.command_state(value["operation_id"]), "succeeded")

    def test_dlux_command_is_spooled_and_finalized_idempotently(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            agent = ComposerAgent(agent_args(root))
            value = command(payload={"backup_mode": "full"})
            agent.store.enqueue_command(value)

            agent.execute_received_command()

            request_path = root / "bridge" / "requests" / f"{value['operation_id']}.json"
            request = json.loads(request_path.read_text(encoding="utf-8"))
            self.assertEqual(request["payload"]["backup_mode"], "full")
            self.assertEqual(agent.store.command_state(value["operation_id"]), "running")

            result_path = root / "bridge" / "results" / f"{value['operation_id']}.json"
            result_path.write_text(json.dumps({
                "operation_id": value["operation_id"],
                "status": "completed",
                "target_version": "1.5.0",
            }), encoding="utf-8")
            agent.process_bridge_results()
            agent.process_bridge_results()

            self.assertEqual(agent.store.command_state(value["operation_id"]), "succeeded")
            events = [item for item in agent.store.pending_outbox() if item["kind"] == "event"]
            self.assertEqual(sum(item["body"]["state"] == "succeeded" for item in events), 1)

    def test_restart_rejects_service_outside_allowlist_without_spawning(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            agent = ComposerAgent(agent_args(root))
            value = command("composer.restart", {"service": "db"})
            agent.store.enqueue_command(value)
            with patch.dict(os.environ, {"COMPOSER_AGENT_RESTART_SERVICES": "web,db"}, clear=True), patch(
                "composer.agent.remote_commands.subprocess.run"
            ) as run:
                agent.execute_received_command()
            run.assert_not_called()
            self.assertEqual(agent.store.command_state(value["operation_id"]), "failed")

    def test_project_restart_filters_protected_services_from_allowlist(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            agent = ComposerAgent(agent_args(Path(temp_dir)))
            value = command("composer.restart", {})
            agent.store.enqueue_command(value)
            with patch.dict(
                os.environ,
                {"COMPOSER_AGENT_RESTART_SERVICES": "web,db,dlux-updater"},
                clear=True,
            ), patch(
                "composer.agent.remote_commands.subprocess.run",
                return_value=SimpleNamespace(returncode=0),
            ) as run:
                agent.execute_received_command()

            child_env = run.call_args.kwargs["env"]
            self.assertEqual(child_env["COMPOSER_RESTART_SERVICES"], "web")
            self.assertEqual(agent.store.command_state(value["operation_id"]), "succeeded")

    def test_recovery_deploy_is_typed_and_runs_composer_update(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            agent = ComposerAgent(agent_args(root))
            value = command(
                "composer.recovery_deploy",
                {"force": True, "reason": "DLUX cannot start"},
            )
            agent.store.enqueue_command(value)
            with patch("composer.agent.remote_commands.subprocess.run", return_value=SimpleNamespace(returncode=0)) as run:
                agent.execute_received_command()
            argv = run.call_args.args[0]
            self.assertIn("update", argv)
            self.assertIn("--force", argv)
            self.assertEqual(agent.store.command_state(value["operation_id"]), "succeeded")

    def test_recovery_deploy_force_requires_a_json_boolean(self):
        with self.assertRaisesRegex(ProtocolError, "JSON boolean"):
            command(
                "composer.recovery_deploy",
                {"force": "false", "reason": "Malformed central request"},
            )


class AgentPairingTests(unittest.TestCase):
    """UI-driven pairing: DjangoLux delivers control URL + one-use code over the
    bridge; the agent redeems it via the standard enroll endpoint."""

    def _write_request(self, agent, operation_id, code, url="https://panel.test"):
        agent._atomic_json(agent.enroll_request_path, {
            "schema_version": 1,
            "operation_id": operation_id,
            "control_url": url,
            "pairing_code": code,
            "requested_at": "2026-07-23T10:00:00+00:00",
        })

    def test_bridge_pairing_enrolls_persists_url_and_is_idempotent(self):
        class Client:
            calls = 0

            def enroll(self, token, capabilities):
                Client.calls += 1
                self.token = token
                return {"agent_id": "paired-agent", "secret": "paired-secret"}

        with tempfile.TemporaryDirectory() as temp_dir:
            agent = ComposerAgent(agent_args(Path(temp_dir)))
            op = str(uuid.uuid4())
            with patch.object(agent, "_build_client", return_value=Client()):
                self._write_request(agent, op, "GOOD-CODE")
                agent.process_enroll_request()
                # idempotent: a repeat of the same operation must not re-enroll
                agent.process_enroll_request()

            self.assertEqual(Client.calls, 1)
            self.assertEqual(
                agent.store.load_credentials(),
                {"agent_id": "paired-agent", "secret": "paired-secret"},
            )
            self.assertEqual(agent.store.get_meta("control_url"), "https://panel.test")
            self.assertEqual(agent.control_url, "https://panel.test")
            self.assertIsNotNone(agent.client)

            status = json.loads(agent.agent_status_path.read_text())
            self.assertTrue(status["enrolled"])
            self.assertEqual(status["control_url"], "https://panel.test")
            self.assertEqual(status["last_enroll"]["state"], "ok")
            self.assertEqual(status["last_enroll"]["operation_id"], op)

    def test_the_status_carries_the_version_of_the_composer_that_deployed(self):
        # DjangoLux read this from its own environment, where it survives only
        # until something other than a deploy recreates the container. The agent
        # is recreated BY the deploy, so its copy is the one that keeps.
        with tempfile.TemporaryDirectory() as temp_dir:
            agent = ComposerAgent(agent_args(Path(temp_dir)))
            with patch.dict(os.environ, {"COMPOSER_VERSION": "1.5.2"}):
                agent.publish_agent_status(force=True)
            status = json.loads(agent.agent_status_path.read_text())
            self.assertEqual(status["deployer_version"], "1.5.2")
            self.assertEqual(status["composer_version"], agent.composer_version,
                             "the agent's own version is a separate fact")

    def test_the_status_file_is_rewritten_at_least_every_heartbeat(self):
        """R2-102: an unchanged status was never rewritten, so its age said nothing."""
        from composer import agent as agent_module

        with tempfile.TemporaryDirectory() as temp_dir:
            agent = ComposerAgent(agent_args(Path(temp_dir)))
            clock = [1000.0]
            with patch.object(agent_module.control_plane.time, "monotonic", side_effect=lambda: clock[0]):
                agent.publish_agent_status()
                first = json.loads(agent.agent_status_path.read_text())
                self.assertEqual(first["heartbeat_seconds"], 60)
                agent.agent_status_path.write_text("{}")
                clock[0] += 30
                agent.publish_agent_status()
                self.assertEqual(agent.agent_status_path.read_text(), "{}", "unchanged within the heartbeat")
                clock[0] += 31
                agent.publish_agent_status()
                self.assertEqual(json.loads(agent.agent_status_path.read_text())["heartbeat_seconds"], 60)

    def test_an_unknown_deployer_is_empty_not_guessed(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            agent = ComposerAgent(agent_args(Path(temp_dir)))
            with patch.dict(os.environ, {}, clear=True):
                agent.publish_agent_status(force=True)
            self.assertEqual(json.loads(agent.agent_status_path.read_text())["deployer_version"], "")

    def test_persisted_control_url_rebuilds_client_after_restart(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            first = ComposerAgent(agent_args(Path(temp_dir)))
            first.store.set_meta("control_url", "https://panel.test")
            # A fresh agent over the same durable store (no env control URL).
            second = ComposerAgent(agent_args(Path(temp_dir)))
            self.assertEqual(second.control_url, "https://panel.test")
            self.assertIsNotNone(second.client)

    def test_enrolled_agent_ignores_conflicting_configured_control_url(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            store = AgentStore(root / "state")
            store.save_credentials("agent-id", "agent-secret")
            store.set_meta("control_url", "https://panel.test")
            args = agent_args(root)
            args.control_url = "https://other-panel.test"

            agent = ComposerAgent(args)

            self.assertEqual(agent.control_url, "https://panel.test")
            self.assertEqual(
                agent.store.get_meta("control_url"), "https://panel.test"
            )

    def test_enrolled_agent_rejects_pairing_request_for_another_panel(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            store = AgentStore(root / "state")
            store.save_credentials("agent-id", "agent-secret")
            store.set_meta("control_url", "https://panel.test")
            agent = ComposerAgent(agent_args(root))
            original_client = agent.client
            operation_id = str(uuid.uuid4())

            self._write_request(
                agent,
                operation_id,
                "UNUSED-CODE",
                url="https://other-panel.test",
            )
            agent.process_enroll_request()

            self.assertEqual(agent.control_url, "https://panel.test")
            self.assertEqual(
                agent.store.get_meta("control_url"), "https://panel.test"
            )
            self.assertIs(agent.client, original_client)
            status = json.loads(agent.agent_status_path.read_text())
            self.assertEqual(status["last_enroll"]["state"], "error")
            self.assertIn("pinned", status["last_enroll"]["error"])

    def test_legacy_credentials_without_a_url_reject_spool_rebinding(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            store = AgentStore(root / "state")
            store.save_credentials("agent-id", "agent-secret")
            agent = ComposerAgent(agent_args(root))
            operation_id = str(uuid.uuid4())

            self._write_request(agent, operation_id, "UNUSED-CODE")
            agent.process_enroll_request()

            self.assertEqual(agent.control_url, "")
            self.assertEqual(agent.store.get_meta("control_url"), "")
            status = json.loads(agent.agent_status_path.read_text())
            self.assertEqual(status["last_enroll"]["state"], "error")
            self.assertIn("pinned", status["last_enroll"]["error"])

    def test_environment_enrollment_pins_control_url(self):
        class Client:
            def enroll(self, token, capabilities):
                return {"agent_id": "agent-id", "secret": "agent-secret"}

        with tempfile.TemporaryDirectory() as temp_dir:
            args = agent_args(Path(temp_dir))
            args.control_url = "https://panel.test/"
            args.enrollment_token = "one-use-token"
            agent = ComposerAgent(args)
            agent.client = Client()

            agent.ensure_enrolled()

            self.assertEqual(
                agent.store.get_meta("control_url"), "https://panel.test"
            )

    def test_pairing_failure_reports_error_and_leaves_agent_unenrolled(self):
        class Client:
            def enroll(self, token, capabilities):
                raise ControlPlaneError("invalid or expired pairing code", status=400)

        with tempfile.TemporaryDirectory() as temp_dir:
            agent = ComposerAgent(agent_args(Path(temp_dir)))
            op = str(uuid.uuid4())
            with patch.object(agent, "_build_client", return_value=Client()):
                self._write_request(agent, op, "BAD-CODE")
                agent.process_enroll_request()

            self.assertIsNone(agent.store.load_credentials())
            status = json.loads(agent.agent_status_path.read_text())
            self.assertFalse(status["enrolled"])
            self.assertEqual(status["last_enroll"]["state"], "error")


if __name__ == "__main__":
    unittest.main()


class AgentOnlyPackageUpdateTests(unittest.TestCase):
    """No composer-executor in the stack, so this loop owns the package trigger.

    Without it a DjangoLux 1.8.0 request on an agent-only stack would never be
    acknowledged, and DjangoLux refuses to queue a second update while one is
    still pending — a permanent wedge, not a slow update.
    """

    def _agent(self, root):
        with patch("composer.agent.ComposerAgent._build_client", return_value=None):
            agent = ComposerAgent(agent_args(root))
        # The re-check after an update reads PyPI; it is not under test here.
        agent.watch.maybe_check_package_availability = lambda force=False: None
        return agent

    def _request(self, agent, **payload):
        base = {"mode": "apply", "target_version": "1.8.0", "backup_mode": "data"}
        base.update(payload)
        agent.watch.package_trigger.write_text(
            json.dumps({"token": "pkg-1", "payload": base}), encoding="utf-8")

    def test_each_tick_follows_the_check_policy_and_answers_check_requests(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            agent = self._agent(Path(temp_dir))
            with patch.object(agent.watch, "apply_check_policy") as policy, \
                 patch.object(agent.watch, "maybe_answer_check_request") as answer, \
                 patch.object(agent.watch, "maybe_check_availability"), \
                 patch.object(agent.watch, "maybe_check_package_availability"), \
                 patch.object(agent, "process_enroll_request"), \
                 patch.object(agent, "process_pending_rotation"), \
                 patch.object(agent, "process_local_update"), \
                 patch.object(agent, "process_bridge_results"), \
                 patch.object(agent, "publish_snapshot"):
                agent.run_once()
            policy.assert_called_once()
            answer.assert_called_once()

    def test_a_package_request_is_processed_when_no_executor_is_configured(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            agent = self._agent(Path(temp_dir))
            self._request(agent)
            with patch("composer.executor_client.executor_configured", return_value=False), \
                 patch.object(agent.watch, "process_package", return_value=0) as processed:
                agent.process_local_update()

            self.assertEqual(processed.call_count, 1)
            self.assertEqual(processed.call_args[0][0]["token"], "pkg-1")

    def test_an_image_request_still_takes_precedence(self):
        """One operation per tick; the image deploy has the wider blast radius."""
        with tempfile.TemporaryDirectory() as temp_dir:
            agent = self._agent(Path(temp_dir))
            agent.watch.trigger.write_text(json.dumps({"token": "img-1"}), encoding="utf-8")
            self._request(agent)
            with patch("composer.executor_client.executor_configured", return_value=False), \
                 patch.object(agent.watch, "process", return_value=0) as image, \
                 patch.object(agent.watch, "process_package", return_value=0) as package:
                agent.process_local_update()

            self.assertEqual(image.call_count, 1)
            self.assertEqual(package.call_count, 0)

    def test_with_an_executor_the_agent_stages_and_delegates_the_swap(self):
        """The agent still holds no Docker authority: it fetches, the executor swaps.

        The executor sits on an internal network and cannot reach PyPI, so this
        is the only half that can stage the wheel — and only its identity, never
        the bytes' provenance, crosses the socket.
        """
        staged = {
            "version": "1.8.0",
            "filename": "django_lux-1.8.0-py3-none-any.whl",
            "sha256": "b" * 64,
        }
        with tempfile.TemporaryDirectory() as temp_dir:
            agent = self._agent(Path(temp_dir))
            self._request(agent)
            with patch("composer.executor_client.executor_configured", return_value=True), \
                 patch("composer.dlux_package_stage.stage_release", return_value=staged) as stage, \
                 patch("composer.executor_client.run_operation", return_value=(0, "")) as op:
                agent.process_local_update()

            self.assertEqual(stage.call_args[0][1], "1.8.0")
            self.assertEqual(op.call_args[0][0], "dlux_package_apply")
            self.assertEqual(op.call_args[0][1], staged)
            ack = json.loads(Path(f"{agent.watch.package_trigger}.ack").read_text(encoding="utf-8"))
            self.assertEqual((ack["token"], ack["exit_code"]), ("pkg-1", 0))

    def test_a_rollback_is_delegated_without_staging_anything(self):
        """Rolling back restores a release already on the volume — no fetch."""
        with tempfile.TemporaryDirectory() as temp_dir:
            agent = self._agent(Path(temp_dir))
            self._request(agent, mode="rollback", target_version="")
            with patch("composer.executor_client.executor_configured", return_value=True), \
                 patch("composer.dlux_package_stage.stage_release") as stage, \
                 patch("composer.executor_client.run_operation", return_value=(0, "")) as op:
                agent.process_local_update()

            stage.assert_not_called()
            self.assertEqual(op.call_args[0][0], "dlux_package_rollback")

    def test_a_staging_failure_never_reaches_the_executor(self):
        """A wheel that could not be fetched or verified is not a swap request."""
        with tempfile.TemporaryDirectory() as temp_dir:
            agent = self._agent(Path(temp_dir))
            self._request(agent)
            with patch("composer.executor_client.executor_configured", return_value=True), \
                 patch("composer.dlux_package_stage.stage_release",
                       side_effect=RuntimeError("PyPI is unreachable")), \
                 patch("composer.executor_client.run_operation") as op:
                agent.process_local_update()

            op.assert_not_called()
            ack = json.loads(Path(f"{agent.watch.package_trigger}.ack").read_text(encoding="utf-8"))
            self.assertEqual(ack["exit_code"], 1, "the request is acked, not left pending")

    def test_a_request_that_cannot_be_run_is_acked_and_reported_as_failed(self):
        for executor in (True, False):
            for kind in ("image", "package"):
                if executor and kind == "image":
                    continue  # the executor runs that one
                for operation_id in ("x", "\ud800", "a\0b"):
                    with self.subTest(executor=executor, kind=kind, operation_id=ascii(operation_id)), \
                         tempfile.TemporaryDirectory() as temp_dir:
                        agent = self._agent(Path(temp_dir))
                        agent.watch.child = ["composer-is-not-installed-here"]
                        trigger = agent.watch.trigger if kind == "image" else agent.watch.package_trigger
                        trigger.write_text(json.dumps({
                            "token": "req-1", "operation_id": operation_id, "payload": {"mode": "rollback"},
                        }), encoding="utf-8")
                        with patch("composer.executor_client.executor_configured", return_value=executor), \
                             patch("composer.watcher.update_requests.sys.executable", "not-installed-here"), \
                             patch.dict(os.environ, {"COMPOSER_EXECUTOR_SOCKET": str(Path(temp_dir) / "no.sock")}):
                            agent.process_local_update()

                        ack = json.loads(Path(f"{trigger}.ack").read_text(encoding="utf-8"))
                        self.assertEqual(ack["token"], "req-1")
                        self.assertNotEqual(ack["exit_code"], 0)
                        [item] = agent.store.pending_outbox()
                        self.assertEqual(item["body"]["state"], "failed")

    def test_the_executors_ack_is_reported_once(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            agent = self._agent(Path(temp_dir))
            agent.store.set_meta("last_reported_ack_token", "img-0")
            Path(f"{agent.watch.trigger}.ack").write_text(
                json.dumps({"token": "img-1", "exit_code": 0, "operation_id": "\ud800"}), encoding="utf-8")
            with patch("composer.executor_client.executor_configured", return_value=True):
                agent.process_local_update()
                agent.process_local_update()

            self.assertEqual(agent.store.get_meta("last_reported_ack_token"), "img-1")
            self.assertEqual(len(agent.store.pending_outbox()), 1)

    def test_a_request_without_a_readable_token_is_acked_by_its_time(self):
        for name in ("trigger", "package_trigger"):
            with self.subTest(trigger=name), tempfile.TemporaryDirectory() as temp_dir:
                agent = self._agent(Path(temp_dir))
                agent.watch.child = ["composer-is-not-installed-here"]
                trigger = getattr(agent.watch, name)
                trigger.write_text(json.dumps({"token": "\ud800", "payload": {"mode": "rollback"}}), encoding="utf-8")
                with patch("composer.executor_client.executor_configured", return_value=False), \
                     patch("composer.watcher.update_requests.sys.executable", "not-installed-here"):
                    agent.process_local_update()

                ack = json.loads(Path(f"{trigger}.ack").read_text(encoding="utf-8"))
                self.assertEqual(ack["token"], f"mtime:{trigger.stat().st_mtime_ns}")

    def test_an_ack_without_a_readable_token_is_not_reported(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            agent = self._agent(Path(temp_dir))
            agent.store.set_meta("last_reported_ack_token", "img-0")
            Path(f"{agent.watch.trigger}.ack").write_text(json.dumps({"token": "\ud800"}), encoding="utf-8")
            with patch("composer.executor_client.executor_configured", return_value=True):
                agent.process_local_update()

            self.assertEqual(agent.store.get_meta("last_reported_ack_token"), "img-0")
            self.assertEqual(agent.store.pending_outbox(), [])

    def test_a_reason_that_cannot_be_written_as_text_is_acked_all_the_same(self):
        for status_file in ("deploy-status.json", None):
            with self.subTest(status_file), tempfile.TemporaryDirectory() as temp_dir:
                agent = self._agent(Path(temp_dir))
                state = agent.watch.package_trigger.parent
                agent.watch.args.status_file = str(state / status_file) if status_file else None
                agent.watch.log_file = str(state / "log.txt")
                (state / "deploy-status.json").write_text(
                    json.dumps({"status": "failed", "request_token": "req-1", "error": "a\ud800b"}), encoding="utf-8")
                agent.watch.package_trigger.write_text(json.dumps({"token": "req-1"}), encoding="utf-8")
                agent.watch.run_package_child = lambda *a, said="" if status_file else "a\ud800b": (1, said)
                with patch("composer.executor_client.executor_configured", return_value=False), \
                     patch("sys.stdout", io.TextIOWrapper(io.BytesIO(), encoding="utf-8")):
                    agent.process_local_update()
                self.assertEqual(agent.watch.read_package_ack()["token"], "req-1")
                self.assertIn("a?b", (state / "log.txt").read_text())

    def test_an_endless_exit_code_and_interval_stop_nothing(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            agent = self._agent(Path(temp_dir))
            agent.store.set_meta("last_reported_ack_token", "img-0")
            Path(f"{agent.watch.trigger}.ack").write_text('{"token": "img-1", "exit_code": Infinity}', encoding="utf-8")
            agent.watch.check_policy_file.write_text(
                '{"schema_version": 1, "interval_seconds": 1' + "0" * 400 + "}", encoding="utf-8")
            with patch("composer.executor_client.executor_configured", return_value=True):
                agent.process_local_update()
            interval = agent.watch.check_interval
            agent.watch.apply_check_policy()
            self.assertEqual(agent.watch.check_interval, interval)
            [item] = agent.store.pending_outbox()
            self.assertEqual(item["body"]["state"], "failed")

    def test_a_very_long_token_counts_as_none(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            agent = self._agent(Path(temp_dir))
            trigger = agent.watch.package_trigger
            trigger.write_text(json.dumps({"token": "é" * 30000}, ensure_ascii=False), encoding="utf-8")
            self.assertEqual(agent.watch.pending_package_request()["token"], f"mtime:{trigger.stat().st_mtime_ns}")

    def test_the_agent_starts_whatever_stands_at_the_names_of_its_folders(self):
        for name, plant in (
            (".", lambda path: path.touch()), (".", lambda path: path.symlink_to(path.parent / "nowhere")),
            ("requests", lambda path: path.touch()), ("results", lambda path: path.symlink_to("nowhere")),
            ("agent-status.json", lambda path: path.mkdir()),
        ):
            with self.subTest(name), tempfile.TemporaryDirectory() as temp_dir, patch("sys.stdout"):
                planted = self._agent(Path(temp_dir)).bridge_dir / name
                if planted.exists():
                    planted.rename(planted.with_name(f"{planted.name}-before"))
                plant(planted)
                agent = self._agent(Path(temp_dir))
                agent.publish_agent_status(force=True)
                self.assertTrue(agent.agent_status_path.is_file())
                self.assertTrue(agent.bridge_requests.is_dir() and agent.bridge_results.is_dir())

    def test_the_agent_starts_when_its_state_folder_is_something_else(self):
        for plant in (lambda path: path.touch(), lambda path: path.symlink_to("nowhere")):
            with tempfile.TemporaryDirectory() as temp_dir, patch("sys.stdout"), \
                 patch("composer.agent.ComposerAgent._build_client", return_value=None):
                state = Path(temp_dir) / "volume" / "state"
                state.parent.mkdir()
                plant(state)
                args = agent_args(Path(temp_dir))
                args.trigger_file, args.bridge_dir, args.status_file = str(state / "image-update-request.json"), None, None
                self.assertTrue(ComposerAgent(args).bridge_requests.is_dir())
                self.assertFalse(state.is_symlink())

    def _on_a_volume(self, base):
        """An agent's arguments on a volume of its own, and the volume."""
        volume = base / "volume"
        (volume / "state").mkdir(parents=True, exist_ok=True)
        args = agent_args(base)
        args.trigger_file, args.bridge_dir, args.status_file = str(volume / "state" / "image-update-request.json"), None, None
        return args, volume

    @patch("composer.agent.ComposerAgent._build_client", return_value=None)
    def test_the_agent_makes_the_folders_an_update_needs_again(self, _client):
        for plant in (lambda path: path.symlink_to("nowhere"), lambda path: path.symlink_to("n" * 300), lambda path: path.touch()):
            with tempfile.TemporaryDirectory() as temp_dir, patch("sys.stdout"):
                args, volume = self._on_a_volume(Path(temp_dir))
                ComposerAgent(args)
                self.assertEqual(os.listdir(volume), ["state"], "none is made where there was none")
                (volume / "failed" / "1.0.0").mkdir(parents=True)
                for name in ("staging", "downloads"):
                    plant(volume / name)
                ComposerAgent(args)
                for name in ("staging", "downloads"):
                    self.assertTrue((volume / name).is_dir() and not (volume / name).is_symlink(), name)
                    self.assertTrue(os.path.lexists(volume / f"{name}.refused"), "what stood there is kept")
                self.assertTrue((volume / "failed" / "1.0.0").is_dir(), "a folder stays as it is")

    @unittest.skipIf(os.geteuid() == 0, "root may write everywhere")
    @patch("composer.agent.ComposerAgent._build_client", return_value=None)
    def test_a_folder_that_cannot_be_put_right_does_not_stop_the_agent(self, _client):
        with tempfile.TemporaryDirectory() as temp_dir, patch("sys.stdout", new_callable=io.StringIO) as said:
            args, volume = self._on_a_volume(Path(temp_dir))
            (volume / "staging").symlink_to("nowhere")
            (volume / "state" / "agent").mkdir()
            volume.chmod(0o555)
            try:
                self.assertTrue(ComposerAgent(args).bridge_requests.is_dir())
            finally:
                volume.chmod(0o755)
            self.assertIn("staging: it is not a folder, and it could not be renamed", said.getvalue())
