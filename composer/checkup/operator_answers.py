"""The questions check --fix asks at a terminal: which ones, what they put into the plan, and writing the answers to the secrets file."""

from pathlib import Path
from typing import Any, Dict, List

from .. import front_proxy, guidance, redis_persistence
from .findings import _result, FAIL, OK, WARN


class OperatorAnswersMixin:
    """Asking, showing and writing the operator's choices."""

    @staticmethod
    def _shown_choice(key: str, value: str) -> str:
        """An answer as the confirmation shows it: never a password or a key."""
        if key == guidance.ADMIN_KEY:
            return "(the password you typed, not shown)"
        if key == guidance.DLUX_KEY:
            return "(not shown here)"
        return value

    def _ask_operator_questions(
        self, results: List[Dict[str, Any]], *, reader=input, stream=None, secret_reader=None,
    ) -> None:
        """Ask the operator-choice findings as questions; record the answers and the skips.

        Only for a terminal run (``guidance.interactive``). Nothing is written
        here: the answers become part of the plan the confirmation lists.
        """
        from .. import update_policy

        choices: Dict[str, str] = {}
        skipped: List[Dict[str, str]] = []
        self._operator_choices, self._skipped_questions = choices, skipped
        found = {result.get("name"): result.get("level") for result in results}
        values = guidance.secret_values(Path("."))
        if values is not None and found.get("front-proxy") == WARN:
            environment = self.build_compose_env()
            try:
                state = front_proxy.inspect(Path("."), self._maintenance_compose_files(), environment)
            except OSError:
                state = None
            if (
                state and not state["set"] and not state["unsupported"]
                and state["compose"] in (front_proxy.PASSED, front_proxy.ABSENT)
                and state["caddyfile"] in (front_proxy.LEGACY, front_proxy.MANAGED)
                and not front_proxy.blocked_reason(Path("."), environment)
            ):
                value = guidance.ask_front_proxy(reader=reader, stream=stream)
                if value is None:
                    skipped.append({"name": "front-proxy", "command": guidance.ASK_AGAIN})
                else:
                    choices[front_proxy.VARIABLE] = value
        readers = {"web", "worker", "composer-agent", "composer-executor"}
        if values is not None and set(self.services) & readers:
            raw = values.get(update_policy.ENV_KEY)
            policy, valid = update_policy.normalize((raw or "").strip("'\""))
            if raw is None or not valid:
                value = guidance.ask_update_policy(
                    policy, path_lists=not self._policy_path_list_readers(), reader=reader, stream=stream,
                )
                if value is None:
                    skipped.append({"name": "update-policy", "command": guidance.ASK_AGAIN})
                else:
                    choices[update_policy.ENV_KEY] = value
        if values is not None and found.get("admin-pass") == WARN:
            password = guidance.ask_admin_pass(**({"reader": secret_reader} if secret_reader else {}), stream=stream)
            if password is None:
                skipped.append({"name": "admin-pass", "command": guidance.ASK_AGAIN})
            else:
                choices[guidance.ADMIN_KEY] = password
        if values is not None and found.get("dlux-key") == WARN and not self._dlux_key_value():
            key, created = guidance.ask_dlux_key(
                reader=reader, **({"secret_reader": secret_reader} if secret_reader else {}), stream=stream,
            )
            if key is None:
                skipped.append({"name": "dlux-key", "command": guidance.ASK_AGAIN})
            else:
                choices[guidance.DLUX_KEY] = key
                self._created_dlux_key = created
        if (
            found.get("redis-persistence") == WARN and found.get("redis-aof-corrupt") != FAIL
            and not redis_persistence.stops_writing((self._redis_definition() or {}).get("command"))
        ):
            if not guidance.ask_redis(reader=reader, stream=stream):
                choices["redis"] = "keep"
                skipped.append({"name": "redis-persistence", "command": guidance.ASK_AGAIN})

    def _write_operator_choices(self, values: Dict[str, str]) -> Dict[str, Any]:
        """Write the answers to the secrets file; the recreate that follows reads them.

        One write, the secrets file's own (a new file renamed over the old one),
        and no message names ``ADMIN_PASS``'s value.
        """
        try:
            path = guidance.set_secret_values(Path("."), values)
        except (OSError, ValueError) as exc:
            return _result(FAIL, "fix:secrets", f"Could not write {', '.join(values)} to the secrets file: {exc}")
        written = dict(getattr(self, "_written_secrets", None) or {})
        written.update(values)
        self._written_secrets = written
        try:
            shown = path.relative_to(Path(".").resolve())
        except ValueError:
            shown = path
        how = (
            f"(only {'that line' if len(values) == 1 else 'those lines'} changed, through a new file renamed over "
            "it, mode 0600, same owner; the file is not copied"
            + ("; ADMIN_PASS's value is not shown)" if guidance.ADMIN_KEY in values else ")")
        )
        if guidance.DLUX_KEY in values and getattr(self, "_created_dlux_key", False):
            if not guidance.show_new_dlux_key(values[guidance.DLUX_KEY]):
                how += " Copy the new DLUX_KEY from that file to a safe place outside this server"
        return _result(OK, "fix:secrets", f"Wrote {', '.join(values)} to {shown} {how}.")
