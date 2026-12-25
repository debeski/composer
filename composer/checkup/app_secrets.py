"""The secrets the app opens and signs in with: DLUX_KEY and the Google and Apple sign-in values, from the secrets file to the services that read them."""

from pathlib import Path
from typing import Any, Dict, Optional

from .. import dlux_key_env, env_file, signin_env, stack_files, stack_lifecycle
from .findings import _result, FAIL, OK, WARN


class AppSecretsMixin:
    """The dlux-key and signin-env findings."""

    def _dlux_key_carriers(self) -> set:
        """The services whose resolved environment carries DLUX_KEY."""
        model = self.compose_config_json()
        services = model.get("services") if isinstance(model, dict) else None
        return {
            name for name, body in (services or {}).items() if dlux_key_env.KEY in dlux_key_env._environment(body)
        }

    def _dlux_key_value(self) -> str:
        return str(self._compose_env_with_secrets().get(dlux_key_env.KEY, "") or "").strip()

    def _dlux_key_state(self) -> Dict[str, Any]:
        """What DjangoLux says locks its stored secrets, from the runtime volume; {} when it says nothing."""
        if "_dlux_key_state_cache" not in self.__dict__:
            self._dlux_key_state_cache = self.runtime_state(self.runtime_volume()).get("secrets_key") or {}
        return self._dlux_key_state_cache

    @staticmethod
    def _add_or_by_hand(missing, preview, adds: str, by_hand) -> Dict[str, str]:
        """``fix`` and ``manual`` for the services in ``missing``: ``--fix`` only where it can edit every one."""
        from ..stack_cleanup import StackCleanupError

        try:
            edits = set(preview()["services"])
        except (OSError, ValueError, StackCleanupError):
            edits = set()
        left = [name for name in missing if name not in edits]
        line = by_hand(left or list(missing))
        if stack_files.in_repository("."):
            if not left:
                return {"fix": stack_files.IN_THE_REPOSITORY, "manual": "in the repository, then deploy"}
            start = stack_files.IN_THE_REPOSITORY if edits else f"{stack_files.NOT_HERE}, and deploy."
            return {"fix": f"{start} {line}", "manual": f"in the repository, then deploy: {line[0].lower()}{line[1:]}"}
        if not left:
            return {"fix": f"Run './start.sh check --fix': {adds}", "manual": line[0].lower() + line[1:]}
        run = "Run './start.sh check --fix' for the rest. " if edits else ""
        return {"fix": f"{run}{line}", "manual": line[0].lower() + line[1:]}

    def _check_dlux_key(self) -> Optional[Dict[str, Any]]:
        """Is there a ``DLUX_KEY``, is it the one the stored secrets need, and do their readers get it?"""
        if not self._stack_on_dlux(dlux_key_env.FLOOR):
            return None
        name, value, state = "dlux-key", self._dlux_key_value(), self._dlux_key_state()
        if state.get("locked"):
            problem = ""
            if env_file.is_quoted(value) and state.get("fingerprint") == dlux_key_env.fingerprint(value[1:-1]):
                return _result(
                    FAIL, name,
                    "DLUX_KEY is in quotes, and the stored secrets were locked with it without them: after the next "
                    "start two-factor sign-in, mail and the server-key backups cannot be opened.",
                    **stack_files.advise({
                        "fix": "Remove the quotes around DLUX_KEY in the secrets file, then run './start.sh'.",
                        "manual": "remove the quotes around DLUX_KEY in the secrets file",
                    }, f"remove the quotes around DLUX_KEY in {stack_files.SETTINGS}"),
                )
            if not value:
                problem = "DLUX_KEY is not set, and the stored secrets are locked with it"
            elif state.get("fingerprint") and state["fingerprint"] != dlux_key_env.fingerprint(value):
                problem = "DLUX_KEY is not the key the stored secrets were locked with"
            if problem:
                put_back = "put the DLUX_KEY this stack had back in the secrets file, then run './start.sh'"
                advice = stack_files.advise(
                    {"fix": f"{put_back[0].upper()}{put_back[1:]}.", "manual": put_back},
                    f"put the DLUX_KEY this stack had back in {stack_files.SETTINGS}")
                return _result(
                    FAIL, name,
                    f"{problem}: two-factor sign-in, mail and the server-key backups cannot be opened.",
                    fix=f"{advice['fix']} A new key does not open them, so Composer creates none.",
                    manual=advice["manual"],
                )
        missing = dlux_key_env.missing_services(self.compose_config_json() or {})
        if missing:
            message = (
                f"The stack does not pass DLUX_KEY to {stack_lifecycle.join(missing)}, so "
                f"{'it' if len(missing) == 1 else 'they'} cannot open what the key locks."
            )
            advice = self._add_or_by_hand(
                missing, lambda: dlux_key_env.preview(".", self._maintenance_compose_files()),
                "it adds the line beside DJANGO_SECRET_KEY.", dlux_key_env.by_hand)
            if not value and stack_files.in_repository("."):
                # Two changes in two places: the lines are the repository's, the value is not.
                key = stack_files.set_dlux_key()
                message += " DLUX_KEY itself is not set either."
                advice = {
                    "fix": f"{advice['fix']} {key['fix']}",
                    "manual": f"pass DLUX_KEY to {stack_lifecycle.join(missing)} in the repository, {key['manual']}",
                }
            return _result(WARN, name, message, **advice)
        if not value:
            return _result(
                WARN, name,
                "DLUX_KEY is not set, so DjangoLux locks its stored secrets with DJANGO_SECRET_KEY and loses them "
                "when that changes.",
                **(stack_files.set_dlux_key() if stack_files.in_repository(".") else {
                    "fix": "Run './start.sh check --fix' at a terminal: it creates a key and shows it once, or takes the "
                    "one you have.",
                    "manual": "set DLUX_KEY in the secrets file to at least 32 random characters, and keep a copy elsewhere",
                }),
            )
        if len(value) < dlux_key_env.MIN_LENGTH:
            return _result(
                WARN, name, f"DLUX_KEY has {len(value)} characters; DjangoLux wants at least {dlux_key_env.MIN_LENGTH}.",
                **stack_files.advise(
                    {"fix": "Set a longer random DLUX_KEY in the secrets file, then run './start.sh'."},
                    f"set a longer random DLUX_KEY in {stack_files.SETTINGS}, keep a copy outside the server"),
            )
        return _result(OK, name, "DLUX_KEY is set and reaches the services that open stored secrets.")

    def _check_signin_env(self) -> Optional[Dict[str, Any]]:
        """Do the Google and Apple sign-in values in the secrets file reach the services that use them?"""
        environment = self._compose_env_with_secrets()
        wanted = signin_env.in_use(environment)
        old = signin_env.old_names(environment)
        if not (wanted or old) or not self._stack_on_dlux(signin_env.FLOOR):
            return None
        name, model = "signin-env", self.compose_config_json() or {}
        if old:
            renames = ", ".join(f"{key} to {signin_env.RENAMED[key]}" for key in old)
            return _result(
                WARN, name,
                f"The secrets file sets {stack_lifecycle.join(old)}, a name only the first 1.19 betas used: "
                "DjangoLux does not read it, so that sign-in uses System Settings alone.",
                **stack_files.advise({
                    "fix": f"Rename {renames} in the secrets file, then run './start.sh check --fix' and './start.sh'.",
                    "manual": f"rename {renames} in the secrets file",
                }, f"rename {renames} in {stack_files.SETTINGS}"),
            )
        missing = signin_env.missing_services(model, wanted)
        if missing:
            return _result(
                WARN, name,
                f"The secrets file sets {stack_lifecycle.join(wanted)}, and the stack does not pass "
                f"{'it' if len(wanted) == 1 else 'them all'} to {stack_lifecycle.join(missing)}: that sign-in does "
                "not work.",
                **self._add_or_by_hand(
                    missing, lambda: signin_env.preview(".", self._maintenance_compose_files(), environment),
                    "it adds the lines beside DLUX_KEY in web and worker.", lambda _missing: signin_env.by_hand()),
            )
        path = signin_env.key_path(environment)
        if signin_env.KEY_FILE in wanted:
            source = signin_env.host_file(path)
            present = bool(source) and Path(source).is_file()
            unmounted = signin_env.unmounted_services(model, path)
            if source and not present:
                return _result(
                    WARN, name, f"Apple's key is expected in {source}, and there is no such file.",
                    **stack_files.advise({
                        "fix": f"Save the .p8 file as {source}, then run './start.sh check --fix' and './start.sh'.",
                        "manual": f"save Apple's .p8 file as {source}",
                    }, f"add Apple's .p8 file to {stack_files.SETTINGS}, as {source}", what="file"),
                )
            if unmounted:
                return _result(
                    WARN, name,
                    f"{signin_env.KEY_FILE} names {path}, which is not mounted in {stack_lifecycle.join(unmounted)}: "
                    "Sign in with Apple does not work.",
                    **({
                        "fix": "Run './start.sh check --fix': it mounts the file in web and worker.",
                        "manual": f"mount Apple's .p8 file at {path} in web and worker, read-only",
                    } if present else stack_files.advise({
                        "fix": f"Save the .p8 file in {signin_env.HOST_FOLDER}/ and set "
                        f"{signin_env.KEY_FILE}={signin_env.EXAMPLE}, then run './start.sh check --fix'.",
                        "manual": f"mount Apple's .p8 file at {path} in web and worker, read-only",
                    }, f"in {stack_files.SETTINGS}, add Apple's .p8 file under {signin_env.HOST_FOLDER}/ and set "
                       f"{signin_env.KEY_FILE}={signin_env.EXAMPLE}", what="file")),
                )
        return _result(OK, name, "The sign-in values in the secrets file reach web and worker.")
