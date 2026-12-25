"""Do web and worker see the SMTP relay's settings, and does the relay check the mail provider's certificate?"""

from pathlib import Path
from typing import Any, Dict, Optional

from .. import relay_env
from ..agent_installer import version_text
from .findings import _result, OK, WARN


class MailRelayMixin:
    """The relay-env and relay-version findings."""

    def _check_relay_env(self) -> Dict[str, Any]:
        """Can DjangoLux's Email step see the SMTP relay's settings (all but the password)?"""
        name = "relay-env"
        try:
            state = relay_env.inspect(Path("."), self._maintenance_compose_files())
        except (OSError, ValueError) as exc:
            return _result(WARN, name, f"Could not read the Compose file: {exc}")
        compose = state["compose_file"] or "compose.yml"
        if state["state"] == relay_env.NO_SERVICE:
            return _result(OK, name, "No smtp-relay service running DjangoLux's relay; nothing to share.")
        if state["state"] == relay_env.CURRENT:
            return _result(
                OK, name, "web and worker see the SMTP relay's host, port, encryption and user, and the relay gets "
                "its certificate settings; the password reaches smtp-relay only."
            )
        if state["state"] == relay_env.LEGACY:
            tls = (
                "SMTP_RELAY_TLS_VERIFY and SMTP_RELAY_CA_FILE in the secrets file do not reach the relay, so it "
                "always verifies the provider's certificate against the system CAs"
            )
            if relay_env.MAIL in state["pending"]:
                message = (
                    f"{compose} passes the SMTP relay's settings to smtp-relay only, so DjangoLux's Email step "
                    "cannot show the host, port, encryption and user the relay uses"
                    + (f", and {tls}." if relay_env.TLS in state["pending"] else ".")
                )
            else:
                message = f"{compose} does not pass the relay's certificate settings: {tls}."
            return _result(
                WARN,
                name,
                message,
                fix="Run './start.sh check --fix' to share the relay's mail and certificate settings through the "
                "x-environment block. The password stays on smtp-relay; web only learns whether one is set.",
            )
        details = "; ".join(state["details"])
        if state["shared_password"]:
            return _result(
                WARN,
                name,
                f"{compose} shares the SMTP relay password with every service that merges x-environment, "
                f"web and worker included ({details}).",
                fix="Move SMTP_RELAY_PASSWORD from the x-environment block to smtp-relay's environment, then "
                "run './start.sh check' again.",
            )
        return _result(
            OK,
            name,
            f"The SMTP relay's settings in {compose} are custom, not managed by Composer ({details}); the "
            "Email step shows only what web receives.",
            fix="To have Composer share them, keep the values in the secrets file (SMTP_RELAY_HOST=...) and "
            "pass them to smtp-relay in the generated form (SMTP_RELAY_HOST: \"${SMTP_RELAY_HOST:-...}\"), "
            "then run './start.sh check --fix'.",
        )

    def _check_relay_version(self) -> Optional[Dict[str, Any]]:
        """Does smtp-relay check the provider's certificate, as DjangoLux's Email step says it does?

        The relay runs the DjangoLux baked into its image: it mounts no runtime volume, so an inline update
        reaches web and worker but not the relay. Only a web on DjangoLux 1.16.2 or later shows the
        certificate check, so only then is the relay's own version read.
        """
        try:
            state = relay_env.inspect(Path("."), self._maintenance_compose_files())
        except (OSError, ValueError):
            return None
        if state.get("state") not in (relay_env.CURRENT, relay_env.LEGACY, relay_env.CUSTOM):
            return None
        floor = relay_env.CERTIFICATE_CHECK
        web = self._running_dlux_version()
        if web is None or tuple(web) < floor:
            return None
        relay = self._dlux_runtime_version(relay_env.SERVICE)
        if relay is None:
            return None
        relay_version = version_text(relay)
        if tuple(relay) >= floor:
            return _result(
                OK, "relay-version",
                f"smtp-relay runs DjangoLux {relay_version}, which checks the mail provider's certificate before "
                "signing in.",
            )
        return _result(
            WARN,
            "relay-version",
            f"smtp-relay runs DjangoLux {relay_version} from the project image while web runs "
            f"{version_text(web)}, so the relay signs in to the mail provider without checking its "
            "certificate, although DjangoLux's Email step shows the check as on. The relay takes DjangoLux from "
            "its image; inline updates do not reach it.",
            fix=f"Move the stack to a project image built on DjangoLux {version_text(floor)} or later (a "
            "project release, or a rebuild from source), then run './start.sh'. The relay then refuses a "
            "provider whose certificate it cannot verify; for a private CA, set SMTP_RELAY_CA_FILE (or "
            "SMTP_RELAY_TLS_VERIFY=False) in the secrets file.",
        )
