"""Which updates the deployment allows (DLUX_UPDATE_POLICY), and which services receive and understand that choice."""

from typing import Any, Dict, List

from .. import stack_files, stack_lifecycle
from ..agent_installer import version_text
from .findings import _result, OK, WARN


def policy_readers(services) -> str:
    """The services among ``services`` that read DLUX_UPDATE_POLICY, as a phrase."""
    from ..update_policy_env import readers

    found = readers(services)
    return stack_lifecycle.join(found) if found else "the services that read it"


class AllowedUpdatesMixin:
    """The update-policy finding and the services that read the policy."""

    def _check_update_policy(self) -> Dict[str, Any]:
        """Which update paths the deployment allows, and whether every reader receives and reads the policy."""
        from .. import update_policy, update_policy_env

        name = "update-policy"
        raw = self._compose_env_with_secrets().get(update_policy.ENV_KEY, "")
        policy, valid = update_policy.normalize(raw)
        detail = f"Update policy {policy}: {update_policy.describe(policy)}."
        model = self.compose_config_json() or {}
        missing = update_policy_env.missing_services(model)
        if missing:
            return _result(
                WARN, name,
                f"{detail} The stack does not pass {update_policy.ENV_KEY} to {', '.join(missing)}, so "
                + ("the resident pair cannot enforce it." if set(missing) & set(update_policy_env.RESIDENTS)
                   else "DjangoLux cannot show or apply it."),
                fix=f"Run './start.sh check --fix': it passes {update_policy.ENV_KEY} to "
                f"{policy_readers((model.get('services') or {}).keys())}. "
                "Then run './start.sh' to recreate them.",
            )
        if not valid:
            return _result(
                WARN, name,
                f"{detail} {update_policy.ENV_KEY} has an unknown value in the secrets file, so it counts as none.",
                **stack_files.advise({
                    "fix": f"Set {update_policy.ENV_KEY} to all, none, or a comma list of inline, image and composer "
                    "in the secrets file, then run './start.sh'.",
                }, f"set {update_policy.ENV_KEY} to all, none, or a comma list of inline, image and composer in "
                   f"{stack_files.SETTINGS}"),
            )
        if update_policy.needs_path_lists(raw):
            older = self._policy_path_list_readers()
            if older:
                return _result(
                    WARN, name,
                    f"{detail} {'; '.join(older)} read {str(raw).strip()} as none, so the app is offered or "
                    "allowed no update.",
                    fix=f"Update them (DjangoLux {version_text(update_policy.PATH_LIST_DJANGOLUX)} or "
                    f"later, './start.sh agent update' for Composer {update_policy.PATH_LIST_COMPOSER} or later), "
                    f"or set {update_policy.ENV_KEY} to all, inline or none.",
                )
        return _result(OK, name, detail)

    def _policy_path_list_readers(self) -> List[str]:
        """The readers too old for a list policy (``image``, ``image,composer``), each as a phrase.

        A reader whose version cannot be read counts as too old: a list it does not know
        refuses every update there."""
        from .. import update_policy, versions
        from ..update_policy_env import RESIDENTS

        older = []
        services = set(self.services)
        if services & {"web", "worker", "dlux-updater"}:
            running = self._running_dlux_version()
            if running is None:
                older.append("DjangoLux (its version could not be read)")
            elif tuple(running) < update_policy.PATH_LIST_DJANGOLUX:
                older.append(f"DjangoLux {version_text(running)}")
        if services & set(RESIDENTS):
            resident = self._resident_agent_version()
            if resident is None:
                older.append("the resident pair (its version could not be read)")
            elif not versions.at_least(resident, update_policy.PATH_LIST_COMPOSER):
                older.append(f"the resident pair (Composer {resident})")
        return older

    def _policy_readers(self, services=None) -> str:
        return policy_readers(self.services if services is None else services)

    def _policy_reader_list(self) -> List[str]:
        from ..update_policy_env import readers

        return readers(getattr(self, "services", None) or ())

    def _policy_carriers(self, added) -> set:
        """The services whose resolved environment carries DLUX_UPDATE_POLICY once ``added`` gain it."""
        from ..update_policy_env import KEY, _environment

        model = self.compose_config_json()
        services = model.get("services") if isinstance(model, dict) else None
        if not isinstance(services, dict):
            return self._shared_environment_services() | {"composer-agent", "composer-executor"} | set(added)
        return {name for name, body in services.items() if KEY in _environment(body)} | set(added)
