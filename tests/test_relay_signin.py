import copy
import json
import tempfile
import unittest
from pathlib import Path
from urllib.parse import parse_qsl

from composer import relay
from composer.relay import OperationError, RelayResponder, build_catalog, parse_operation, perform
from tests.test_relay import FakeConnection, FakeResponse, public_resolver

TOKEN_PARAMS = {
    "grant_type": "authorization_code",
    "code": "4/0AeanS0Zexample-code_value.1",
    "code_verifier": "v" * 43,
    "redirect_uri": "https://app.example.com/accounts/social/google/callback/",
    "client_id": "1234-abc.apps.googleusercontent.com",
}

FORM_OP = {
    "name": "acme.token",
    "method": "POST",
    "url": "https://auth.example.com/token",
    "params": {"code": {"type": "string", "max": 64, "pattern": "^[a-z0-9]+$"}},
    "auth": {"placement": "form", "name": "client_secret"},
    "response": {"type": "json", "fields": ["id_token"]},
}


def call(name, params, secret, body, status=200, content_type="application/json; charset=utf-8"):
    FakeConnection.instances.clear()
    FakeConnection.response = FakeResponse(status=status, body=json.dumps(body).encode(), content_type=content_type)
    operation = build_catalog(None).operations[name]
    return perform(operation, params, secret, resolver=public_resolver, connection_factory=FakeConnection)


class FormOperationParseTests(unittest.TestCase):
    def test_post_with_form_parameters_and_form_auth_parses(self):
        op = parse_operation(FORM_OP)
        self.assertEqual((op.method, op.params["code"].where, op.auth["placement"]), ("POST", "form", "form"))
        self.assertEqual(op.describe()["method"], "POST")

    def test_form_parameters_and_form_auth_need_post(self):
        for change in (
            {"method": "GET"},
            {"method": "GET", "auth": None, "params": {"code": {"type": "string", "in": "form"}}},
        ):
            raw = copy.deepcopy(FORM_OP)
            for key, value in change.items():
                if value is None:
                    raw.pop(key)
                else:
                    raw[key] = value
            with self.subTest(change=change), self.assertRaises(OperationError):
                parse_operation(raw)

    def test_a_form_secret_cannot_collide_with_a_parameter(self):
        raw = copy.deepcopy(FORM_OP)
        raw["auth"]["name"] = "code"
        with self.assertRaises(OperationError):
            parse_operation(raw)

    def test_field_max_is_bounded_and_json_only(self):
        for response in (
            {"type": "json", "fields": ["id_token"], "field_max": 0},
            {"type": "json", "fields": ["id_token"], "field_max": 16385},
            {"type": "text", "field_max": 100},
        ):
            with self.subTest(response=response), self.assertRaises(OperationError):
                parse_operation({**FORM_OP, "response": response})

    def test_get_operations_are_unchanged(self):
        op = parse_operation({"name": "acme.page", "url": "https://acme.example.com/p", "response": {"type": "text"}})
        self.assertEqual((op.method, op.field_max), ("GET", relay.DEFAULT_FIELD_MAX))


class SigninOperationTests(unittest.TestCase):
    def test_the_four_operations_are_built_in_and_pinned(self):
        ops = build_catalog(None).operations
        self.assertEqual(
            {name: (ops[name].method, ops[name].host, ops[name].path) for name in ops if name.startswith("signin.")},
            {
                "signin.google.token": ("POST", "oauth2.googleapis.com", "/token"),
                "signin.google.keys": ("GET", "www.googleapis.com", "/oauth2/v3/certs"),
                "signin.apple.token": ("POST", "appleid.apple.com", "/auth/token"),
                "signin.apple.keys": ("GET", "appleid.apple.com", "/auth/keys"),
            },
        )

    def test_token_exchange_posts_a_form_with_the_sealed_secret_and_returns_only_the_id_token(self):
        id_token = "h." + "p" * 3000 + ".s"
        out = call("signin.google.token", TOKEN_PARAMS, "GOCSPX-secret",
                   {"id_token": id_token, "access_token": "ya29.leak", "refresh_token": "1//leak", "expires_in": 3599})
        self.assertEqual(out["data"], {"id_token": id_token})
        connection = FakeConnection.instances[0]
        method, target, headers = connection.sent
        self.assertEqual((method, target), ("POST", "/token"))
        self.assertEqual(headers["Content-Type"], "application/x-www-form-urlencoded")
        self.assertEqual(int(headers["Content-Length"]), len(connection.body))
        self.assertEqual(dict(parse_qsl(connection.body.decode())), {**TOKEN_PARAMS, "client_secret": "GOCSPX-secret"})
        self.assertNotIn("client_secret", target)

    def test_a_long_id_token_is_not_cut(self):
        id_token = "x" * 8192
        out = call("signin.apple.token", {**TOKEN_PARAMS, "client_id": "com.example.web"}, "eyJ.client.secret",
                   {"id_token": id_token})
        self.assertEqual(out["data"]["id_token"], id_token)

    def test_the_exchange_needs_its_secret(self):
        with self.assertRaises(relay.RelayFailure) as caught:
            call("signin.google.token", TOKEN_PARAMS, None, {})
        self.assertEqual(caught.exception.code, "credentials")

    def test_parameters_outside_their_patterns_are_refused_before_any_connection(self):
        for change in (
            {"grant_type": "refresh_token"},
            {"code": "short"},
            {"code": "has space in it"},
            {"code_verifier": "v" * 42},
            {"code_verifier": "v" * 129},
            {"redirect_uri": "http://app.example.com/cb/"},
            {"redirect_uri": "https://app.example.com/cb/?next=https://evil.example"},
            {"redirect_uri": "https://user@evil.example/cb/"},
            {"redirect_uri": "javascript:alert(1)"},
            {"client_id": "id with space"},
            {"scope": "openid"},
        ):
            with self.subTest(change=change), self.assertRaises(relay.RelayFailure) as caught:
                call("signin.google.token", {**TOKEN_PARAMS, **change}, "s", {"id_token": "t"})
            self.assertEqual(caught.exception.code, "invalid")
            self.assertEqual(FakeConnection.instances, [])

    def test_local_development_redirects_are_accepted(self):
        for uri in ("http://localhost:8000/accounts/social/google/callback/", "http://127.0.0.1/cb/"):
            with self.subTest(uri=uri):
                call("signin.google.token", {**TOKEN_PARAMS, "redirect_uri": uri}, "s", {"id_token": "t"})

    def test_a_provider_refusal_reports_a_stable_code(self):
        for status, code in ((400, "provider"), (401, "credentials"), (500, "provider")):
            with self.subTest(status=status), self.assertRaises(relay.RelayFailure) as caught:
                call("signin.google.token", TOKEN_PARAMS, "s", {"error": "invalid_grant"}, status=status)
            self.assertEqual(caught.exception.code, code)

    def test_keys_return_only_the_public_key_columns(self):
        document = {"keys": [
            {"kid": "k1", "kty": "RSA", "alg": "RS256", "use": "sig", "n": "n" * 342, "e": "AQAB", "x5c": ["cert"]},
            {"kid": "k2", "kty": "RSA", "alg": "RS256", "use": "sig", "n": "m" * 342, "e": "AQAB"},
        ]}
        out = call("signin.apple.keys", {}, None, document)
        self.assertEqual(out["data"]["keys.[].kid"], ["k1", "k2"])
        self.assertEqual(out["data"]["keys.[].n"], ["n" * 342, "m" * 342])
        self.assertNotIn("x5c", json.dumps(out["data"]))
        self.assertEqual(FakeConnection.instances[0].sent[0], "GET")

    def test_the_responder_answers_a_sealed_exchange_end_to_end(self):
        from tests.test_relay import seal

        state, agent = Path(tempfile.mkdtemp()), Path(tempfile.mkdtemp())
        seen = {}

        def fake_perform(operation, params, secret):
            seen.update(op=operation.name, params=params, secret=secret)
            return {"http_status": 200, "content_type": "application/json", "bytes": 10, "data": {"id_token": "a.b.c"}}

        responder = RelayResponder(state, agent, None, composer_version="test", perform_call=fake_perform)
        responder.answer()
        key_doc = json.loads((state / "relay" / "public-key.json").read_text())
        operation_id = "8f0e7a7e-0c55-4c1e-9d8e-3f0f6f4c2a11"
        from datetime import datetime, timedelta, timezone
        now = datetime.now(timezone.utc)
        request = {
            "schema_version": 1, "operation_id": operation_id, "op": "signin.google.token", "params": TOKEN_PARAMS,
            "sealed": seal(key_doc, "GOCSPX-secret", operation_id, "signin.google.token"),
            "created_at": now.isoformat(), "expires_at": (now + timedelta(seconds=60)).isoformat(),
        }
        (state / "relay" / "requests" / f"{operation_id}.json").write_text(json.dumps(request))
        responder.answer()
        result = json.loads((state / "relay" / "results" / f"{operation_id}.json").read_text())
        self.assertEqual((result["status"], result["data"]), ("ok", {"id_token": "a.b.c"}))
        self.assertEqual(seen, {"op": "signin.google.token", "params": TOKEN_PARAMS, "secret": "GOCSPX-secret"})
        self.assertNotIn("GOCSPX-secret", json.dumps(result))


if __name__ == "__main__":
    unittest.main()
