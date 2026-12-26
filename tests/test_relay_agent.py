import json
import os
import tempfile
import threading
import time
import unittest
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import MagicMock, patch

from composer import dlux_release_source, relay
from composer.agent import ComposerAgent
from composer.relay import operation_digest
from tests.test_agent import agent_args

PAGE = {
    "name": "finance.rates_page",
    "url": "https://rates.example.com/exchange/",
    "response": {"type": "text", "max_bytes": 4096},
}


class AgentRelayTests(unittest.TestCase):
    def test_the_agent_loop_answers_relay_requests_through_the_responder(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            declared = root / "relay"
            declared.mkdir()
            (declared / "operations.json").write_text(json.dumps({"schema_version": 1, "operations": [PAGE]}))
            (declared / "operations.lock").write_text(json.dumps(
                {"schema_version": 1, "operations": {PAGE["name"]: operation_digest(PAGE)}}))
            with patch.dict(os.environ, {"COMPOSER_RELAY_DIR": str(declared)}):
                agent = ComposerAgent(agent_args(root))
                agent.process_relay()
                agent._relay._perform = lambda op, params, secret=None: {
                    "http_status": 200, "content_type": "text/html", "bytes": 2, "data": "hi"}
                oid = str(uuid.uuid4())
                created = datetime.now(timezone.utc)
                request = agent._relay.requests / f"{oid}.json"
                request.write_text(json.dumps({
                    "schema_version": 1, "operation_id": oid, "op": PAGE["name"], "params": {}, "sealed": None,
                    "created_at": created.isoformat(), "expires_at": (created + timedelta(seconds=30)).isoformat(),
                }))
                agent.process_relay()
            result = json.loads((agent._relay.results / f"{oid}.json").read_text())
            self.assertEqual((result["status"], result["data"]), ("ok", "hi"))
            # The private key lives in the agent's own state directory, not on the shared volume.
            self.assertTrue((root / "state" / "relay-keys.json").exists())
            self.assertFalse(list(agent._relay.root.rglob("relay-keys.json")))

    def test_run_once_calls_process_relay(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            agent = ComposerAgent(agent_args(Path(temp_dir)))
            agent.watch = MagicMock()
            for name in ("process_enroll_request", "process_pending_rotation", "process_local_update",
                         "process_bridge_results", "publish_snapshot"):
                setattr(agent, name, MagicMock())
            agent.process_relay = MagicMock()
            agent.run_once()
            agent.process_relay.assert_called_once_with()

    def test_a_slow_attestation_check_at_start_up_does_not_hold_the_relay(self):
        # S4: the first package-availability check (PyPI attestation) ran in the
        # agent loop and held relay requests for minutes after start-up.
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            declared = root / "relay"
            declared.mkdir()
            (declared / "operations.json").write_text(json.dumps({"schema_version": 1, "operations": [PAGE]}))
            (declared / "operations.lock").write_text(json.dumps(
                {"schema_version": 1, "operations": {PAGE["name"]: operation_digest(PAGE)}}))
            args = agent_args(root)
            args.once = False
            args.interval = 1
            entered, release = threading.Event(), threading.Event()

            def slow_attestation(candidate, *_args, **_kwargs):
                entered.set()
                release.wait(30)
                raise dlux_release_source.ReleaseSourceError("released")

            candidate = dlux_release_source.ReleaseCandidate(
                "9.9.9", "django_lux-9.9.9-py3-none-any.whl",
                "https://files.pythonhosted.org/django_lux-9.9.9-py3-none-any.whl", "0" * 64)
            perform = MagicMock(return_value={
                "http_status": 200, "content_type": "text/html", "bytes": 2, "data": "hi"})
            responder = relay.RelayResponder

            def offline_responder(*a, **kw):
                return responder(*a, perform_call=perform, **kw)
            with patch.dict(os.environ, {"COMPOSER_RELAY_DIR": str(declared)}), \
                    patch.object(dlux_release_source.fetching, "resolve_candidate", return_value=candidate), \
                    patch.object(dlux_release_source.fetching, "download_wheel",
                                 side_effect=lambda candidate, destination, **_k: Path(destination)), \
                    patch.object(dlux_release_source.fetching, "verify_attestation", side_effect=slow_attestation), \
                    patch.object(relay, "RelayResponder", offline_responder):
                agent = ComposerAgent(args)
                runner = threading.Thread(target=agent.run, daemon=True)
                runner.start()
                try:
                    self.assertTrue(entered.wait(10), "the start-up package check never ran")
                    requests = root / "relay" / "requests"
                    requests.mkdir(parents=True, exist_ok=True)
                    oid = str(uuid.uuid4())
                    created = datetime.now(timezone.utc)
                    # Renamed into place, as DjangoLux does: the agent is already reading this folder.
                    arriving = requests / f".{oid}.tmp"
                    arriving.write_text(json.dumps({
                        "schema_version": 1, "operation_id": oid, "op": PAGE["name"], "params": {},
                        "sealed": None, "created_at": created.isoformat(),
                        "expires_at": (created + timedelta(seconds=30)).isoformat(),
                    }))
                    arriving.rename(requests / f"{oid}.json")
                    result = root / "relay" / "results" / f"{oid}.json"
                    deadline = time.monotonic() + 10
                    while not result.exists() and time.monotonic() < deadline:
                        time.sleep(0.1)
                    self.assertFalse(release.is_set())
                    self.assertTrue(result.exists(), "the relay waited on the attestation check")
                    self.assertEqual(json.loads(result.read_text())["status"], "ok")
                finally:
                    release.set()
                    agent.stop_event.set()
                    runner.join(10)
                self.assertFalse(runner.is_alive())


if __name__ == "__main__":
    unittest.main()
