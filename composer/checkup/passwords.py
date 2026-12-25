"""The passwords a stack starts with: the first admin account's and the database's. The findings, the question before a first start, and the notice when no admin account was created."""

import os
import re
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from .. import guidance, stack_files, stack_lifecycle
from .findings import _result, OK, WARN


class PasswordsMixin:
    """ADMIN_PASS and POSTGRES_PASSWORD."""

    # --- The first admin and the database password ------------------------------

    def _compose_value(self, key: str) -> Tuple[bool, Optional[str], bool]:
        """``(referenced, value, supplied)`` for ``key`` as the Compose files set it, resolved as Compose would.

        ``supplied``: the environment or the secrets file sets it, so the value
        is not the Compose default. The value stays in this process.
        """
        pattern = re.compile(rf"^[ \t]*{re.escape(key)}[ \t]*:[ \t]*(.+?)[ \t]*$", re.MULTILINE)
        for name in self._maintenance_compose_files():
            try:
                match = pattern.search(Path(name).read_text(encoding="utf-8", errors="replace"))
            except OSError:
                continue
            if match:
                written = getattr(self, "_written_secrets", None) or {}
                if key in written:
                    return True, written[key], True
                raw = match.group(1).split(" #", 1)[0].strip().strip("'\"")
                values = guidance.secret_values(Path(".")) or {}
                supplied = key in os.environ or key in values
                return True, self.resolve_compose_value(raw), supplied
        return False, None, False

    ADMIN_WAY_OUT = (
        "Set ADMIN_PASS in the secrets file and run './start.sh' again, run './start.sh check --fix' at a terminal to "
        "be asked for it, or create the account now with './start.sh run -m web createsuperuser'."
    )

    def _admin_way_out(self) -> Dict[str, str]:
        """Setting the password, or creating the account; ``check --fix`` asks for none where a pipeline owns the files."""
        account = "./start.sh run -m web createsuperuser"
        if not stack_files.in_repository("."):
            return {"fix": self.ADMIN_WAY_OUT, "manual": f"set ADMIN_PASS in the secrets file, or '{account}'"}
        advice = stack_files.in_the_settings(f"set ADMIN_PASS in {stack_files.SETTINGS}")
        return {
            "fix": f"{advice['fix']} Or create the account now with '{account}'.",
            "manual": f"{advice['manual']}, or '{account}'",
        }

    def _check_admin_pass(self) -> Optional[Dict[str, Any]]:
        """Will the migrator create the first admin? Only when ``ADMIN_PASS`` is set and not ``admin``."""
        referenced, value, _supplied = self._compose_value(guidance.ADMIN_KEY)
        if not referenced:
            return None
        if not guidance.admin_pass_unset(value):
            return _result(OK, "admin-pass", f"ADMIN_PASS is set. {guidance.ADMIN_WHY}")
        what = "empty" if not str(value or "").strip() else "the default 'admin'"
        return _result(
            WARN,
            "admin-pass",
            f"ADMIN_PASS is {what}, so DjangoLux's migrator creates no admin account: a stack that has none yet "
            f"starts with no account to sign in with. {guidance.ADMIN_WHY}",
            **self._admin_way_out(),
        )

    def _check_admin_pass_default(self) -> Optional[Dict[str, Any]]:
        """Does a Compose file still give ``ADMIN_PASS`` the default ``admin``? Reported only while one does."""
        from .. import admin_pass_env

        try:
            state = admin_pass_env.inspect(Path("."), self._maintenance_compose_files())
        except (OSError, ValueError):
            return None
        if not state["files"]:
            return None
        files = state["files"]
        receivers = [
            "every service that merges x-environment" if name == admin_pass_env.SHARED_BLOCK else name
            for name in state["services"]
        ]
        return _result(
            WARN,
            "admin-pass-default",
            f"{', '.join(files)} pass{'es' if len(files) == 1 else ''} ADMIN_PASS to "
            f"{stack_lifecycle.join(receivers)} with the default 'admin', so without ADMIN_PASS in the "
            "secrets file they receive the published password. DjangoLux's scaffold passes it with no default.",
            fix="Run './start.sh check --fix': it drops the default and leaves the secrets file alone.",
            manual=f"change ${{ADMIN_PASS:-admin}} to {admin_pass_env.VALUE} in {', '.join(files)}",
        )

    def _check_postgres_password(self) -> Optional[Dict[str, Any]]:
        """Is the database password the published default ``admin_pass``? Reported only, never changed."""
        referenced, value, supplied = self._compose_value("POSTGRES_PASSWORD")
        if not referenced:
            return None
        if value != "admin_pass" and value:
            return _result(OK, "postgres-password", "POSTGRES_PASSWORD is not the published default.")
        why = (
            "is the published default admin_pass" if supplied
            else "is not set, so the Compose default admin_pass applies"
        )
        return _result(
            WARN,
            "postgres-password",
            f"POSTGRES_PASSWORD {why}: anything that reaches the database on its network signs in with a password "
            "anyone can look up.",
            **stack_files.advise({
                "fix": "Before the first start, set a long random POSTGRES_PASSWORD in the secrets file. A database "
                "already in use keeps the password it was created with: change it inside PostgreSQL first (ALTER USER … "
                "PASSWORD …), then set the same value in the secrets file and run './start.sh'. Composer does not "
                "rotate it.",
                "manual": "change the password inside PostgreSQL first, then set POSTGRES_PASSWORD in the secrets file",
            }, "change the password inside PostgreSQL first (ALTER USER … PASSWORD …) unless the database was never "
               f"started, set the same POSTGRES_PASSWORD in {stack_files.SETTINGS}"),
        )

    def ask_first_admin(self, stdin=None, reader=None) -> None:
        """Before the first ``up`` of a stack (no deploy record): ask for ``ADMIN_PASS`` at a terminal.

        Without a terminal, with ``-y``, or when skipped, the deploy goes on and
        ``no_admin_notice`` names the way out at the end. An answer is written to
        the secrets file atomically (0600) and passed to this deploy.
        """
        from ..confirmation import assume_yes_from_env
        from ..downgrade_guard import read_deployed_image

        stream = sys.stdin if stdin is None else stdin
        try:
            terminal = bool(stream.isatty())
        except (AttributeError, ValueError):
            terminal = False
        if not terminal or assume_yes_from_env() or getattr(self, "assume_yes", False) or read_deployed_image():
            return
        referenced, value, _supplied = self._compose_value(guidance.ADMIN_KEY)
        if not referenced or not guidance.admin_pass_unset(value):
            return
        answer = guidance.ask_admin_pass(**({"reader": reader} if reader else {}))
        if not answer:
            return
        try:
            path = guidance.set_secret_values(Path("."), {guidance.ADMIN_KEY: answer})
        except (OSError, ValueError) as exc:
            print(f"⚠ ADMIN_PASS was not written: {exc}", file=sys.stderr)
            return
        os.environ[guidance.ADMIN_KEY] = answer
        print(f"🔐 ADMIN_PASS written to {path.name if path.parent == Path('.').resolve() else path}; "
              "this first start creates the admin account.")

    def no_admin_notice(self) -> List[str]:
        """After a start: say so when no admin account was created, from the migrator's own line where it can be read."""
        referenced, value, _supplied = self._compose_value(guidance.ADMIN_KEY)
        if not referenced or not guidance.admin_pass_unset(value):
            return []
        line = ""
        for service in self.migration_applier_services() or ["worker", "web"]:
            ok, out, err = self.run_docker_compose(["logs", "--no-color", "--tail", "400", service], timeout=20)
            text = f"{out or ''}\n{err or ''}"
            if "Superuser admin already exists" in text:
                return []
            found = [raw.split("|", 1)[-1].strip() for raw in text.splitlines() if "No superuser created" in raw]
            if found:
                line = found[-1]
                break
        what = line or "ADMIN_PASS is empty or 'admin', so the migrator creates no admin account on a stack that has none."
        return [f"No admin account was created. {what}", f"Way out: {self._admin_way_out()['fix']}"]
