"""The secrets file: present, readable by the launcher and by composer-executor, closed to others, and holding what Compose needs."""

import json
import os
import stat
from pathlib import Path
from typing import Any, Dict, Optional

from .. import env_file, stack_files, stack_lifecycle
from .findings import _result, FAIL, OK, WARN


class SecretsAccessMixin:
    """Findings about the secrets file and the variables Compose requires."""

    def _check_secrets(self) -> Dict[str, Any]:
        candidates = self.plaintext_env_candidates()
        if not candidates:
            unsupplied = self.unsupplied_secrets_file_keys()
            if unsupplied:
                shown = ", ".join(unsupplied[:8]) + (f" and {len(unsupplied) - 8} more" if len(unsupplied) > 8 else "")
                return _result(
                    FAIL,
                    "secrets",
                    "No secrets file found (.env / secrets/.env / .secrets/.env), and nothing else supplies "
                    f"{shown}, which the Compose file reads from it. A deploy would run on the Compose file's "
                    "built-in defaults: a placeholder secret key and default database credentials.",
                    fix="Restore the secrets file (usually .secrets/.env, from your backup), or supply those "
                    "variables through the environment, then run the check again.",
                )
            return _result(
                WARN,
                "secrets",
                "No plaintext env file found (.env / secrets/.env / .secrets/.env).",
                fix="Create the env file the deployment expects, or confirm secrets come from the environment.",
            )
        path = candidates[0]
        try:
            values = self.parse_env_file(path)
        except OSError as exc:
            return _result(
                FAIL,
                "secrets",
                f"This Composer process cannot open {path}: {exc}. "
                "Operations cannot validate the deployment's configuration values. "
                "A terminal check may still pass when its launcher has different permissions.",
                fix=self.unreadable_secret_hint(Path(path)),
            )
        except ValueError as exc:
            return _result(FAIL, "secrets", f"Secrets file {path} could not be parsed: {exc}")
        if not values:
            return _result(
                FAIL,
                "secrets",
                f"Secrets file {path} contains no environment values.",
                fix="Populate the env file; an empty file silently falls through to compose defaults.",
            )
        resident = None
        if not getattr(self, "resident_check", False) and "composer-executor" in self.services:
            resident = self._check_executor_secret_access(Path(path))
            if resident is not None and resident["level"] != OK:
                return resident
        if len(candidates) > 1:
            shadowed = ", ".join(str(other) for other in candidates[1:])
            return _result(
                WARN,
                "secrets",
                f"{path} shadows {shadowed}: './start.sh' and Composer read only {path}, the first of .env, "
                f"secrets/.env and .secrets/.env that exists, so {shadowed} is not used. A deploy then runs on "
                "whatever it lacks from the Compose file's defaults.",
                fix=f"Move {path} out of the project folder (into .xclude/, for example), or merge its keys into "
                f"{candidates[-1]} first.",
                manual=f"move {path} aside so {candidates[-1]} is read",
            )
        loose = self._loose_secrets_mode(Path(path))
        if loose is not None:
            return loose
        return resident or _result(OK, "secrets", f"Secrets source {path} readable ({len(values)} value(s)).")

    @staticmethod
    def _loose_secrets_mode(path: Path) -> Optional[Dict[str, Any]]:
        """WARN when the secrets file's group or others may read or write it (DjangoLux writes it 0600)."""
        try:
            mode = stat.S_IMODE(os.stat(path).st_mode)
        except OSError:
            return None
        if not mode & 0o077:
            return None
        who = " and ".join(name for name, bits in (("its group", 0o070), ("other users", 0o007)) if mode & bits)
        return _result(
            WARN,
            "secrets",
            f"{path} is mode {mode:04o}: {who} on this host can read the deployment's secrets (the database "
            "password, SECRET_KEY).",
            fix=f"Run 'chmod 600 {path}'. The user that runs ./start.sh keeps reading it, and composer-executor "
            "reads it through its DAC_OVERRIDE capability.",
            manual=f"chmod 600 {path}",
        )

    def _check_secret_quotes(self) -> Optional[Dict[str, Any]]:
        """WARN on a secrets value in quotes: the containers get the quotes too. Names it, never shows it."""
        for path in self.plaintext_env_candidates()[:1]:
            try:
                names = env_file.quoted(self.parse_env_file(path))
            except (OSError, ValueError):
                return None
            if names:
                one = len(names) == 1
                return _result(
                    WARN, "secret-quotes",
                    f"{path} has {stack_lifecycle.join(names)} in quotes, and the quotes are part of the value{'' if one else 's'}: "
                    f"Docker does not remove them, so the containers get {'it' if one else 'them'} with the quotes.",
                    **stack_files.advise({
                        "fix": "On a stack that never ran, remove the quotes. On a running one, keep them around a password "
                        "or a key (the database and the stored data were made with them), and remove them only where the "
                        "value does not work, such as an address or a switch. Then run './start.sh'.",
                        "manual": f"check the quotes around {', '.join(names)} in {path}",
                    }, f"check the quotes around {', '.join(names)} in {stack_files.SETTINGS}: on a running stack keep them "
                       "around a password or a key (the database and the stored data were made with them), and remove them "
                       "only where the value does not work"),
                )
        return None

    def _stack_never_started(self) -> bool:
        """True when Docker answers and none of the stack's containers has ever started."""
        ok, out, _err = self.run_docker_compose(["ps", "--all", "--quiet"], timeout=20)
        if not ok:
            return False
        if not out.strip():
            return True
        states = self._container_states()
        return bool(states) and all(entry["state"] == "created" for entry in states)

    def _check_executor_secret_access(self, path: Path) -> Dict[str, Any]:
        # Open without reading or returning values, under the executor's own identity.
        probe = """import json,os,sys
from pathlib import Path
uid=os.geteuid(); host_uid=None
for line in Path('/proc/self/uid_map').read_text().splitlines():
 start,host,length=map(int,line.split())
 if start<=uid<start+length: host_uid=host+uid-start; break
try:
 with open(sys.argv[1],'rb'): pass
 readable=True
except OSError: readable=False
print(json.dumps({'readable':readable,'host_uid':host_uid}))
"""
        ok, out, _err = self.run_docker_compose(
            ["exec", "-T", "composer-executor", "python", "-c", probe, str(path.absolute())], timeout=15,
        )
        try:
            data = json.loads(out) if ok else {}
        except (ValueError, TypeError):
            data = {}
        if data.get("readable") is True:
            return _result(OK, "secrets", f"Secrets source {path} is readable by the launcher and deployment executor.")
        if data.get("readable") is not False:
            if self._stack_never_started():
                return _result(
                    OK, "secrets",
                    f"Secrets source {path} is readable by the launcher. The stack has not started yet, so "
                    "deployment-executor access is checked once './start.sh' has started composer-executor.",
                )
            return _result(WARN, "secrets", f"The launcher can read {path}, but deployment-executor access could not be verified.",
                           fix="Ensure composer-executor is running, then run ./start.sh check again.")
        uid = data.get("host_uid")
        if not isinstance(uid, int) or isinstance(uid, bool) or uid < 0:
            return _result(FAIL, "secrets", f"The launcher can read {path}, but the deployment executor cannot.",
                           fix="Check the deployment executor's host UID and file/directory access on the VM; keep secrets restricted.")
        return _result(FAIL, "secrets", f"The launcher can read {path}, but the deployment executor (host UID {uid}) cannot. "
                       "Operations cannot validate the deployment configuration under that identity.",
                       fix=self.unreadable_secret_hint(path, mapped_uid=uid))

    def _check_required_vars(self) -> Dict[str, Any]:
        required = self.required_compose_vars()
        if not required:
            return _result(OK, "env-vars", "No externally-required compose variables are unmet.")
        injected = self.injected_compose_vars() - ({"NGINX_PORT"} if self.compose_file else set())
        available = set(os.environ) | injected
        inherited = self.inherited_secret_keys() or []
        available.update(inherited)
        for candidate in self.plaintext_env_candidates():
            try:
                available.update(self.parse_env_file(candidate).keys())
            except (OSError, ValueError):
                continue
        missing = sorted(required - available)
        if missing:
            return _result(
                FAIL,
                "env-vars",
                "Compose references variables with no value: " + ", ".join(missing),
                fix="Add them to the env file or the environment (${VAR:-default} would make them optional).",
            )
        return _result(OK, "env-vars", f"All {len(required)} required compose variable(s) are supplied.")
