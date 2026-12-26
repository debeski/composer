"""Which Composer services the stack has, how they are started, and which service can reach Docker."""

import json
from pathlib import Path
from typing import Any, Dict, Optional

from .. import agent_installer, stack_lifecycle
from .dlux_release import CELERY_DROPPED_FLOOR
from .findings import _result, FAIL, OK, WARN


class DockerAuthorityMixin:
    """Findings about the resident topology, the role commands and docker-socket-proxy."""

    def _check_topology(self) -> Dict[str, Any]:
        services = set(self.services)
        has_agent = "composer-agent" in services
        has_executor = "composer-executor" in services
        has_legacy = "composer-updater" in services
        has_proxy = "docker-socket-proxy" in services
        if has_agent and has_legacy:
            return _result(
                FAIL,
                "topology",
                "Conflicting composer-agent and composer-updater services detected.",
                fix=(
                    "Review the mixed topology manually; Composer refuses to guess "
                    "which generated block owns the deployment."
                ),
            )
        if has_executor and not has_agent:
            return _result(
                WARN,
                "topology",
                "composer-executor is present without composer-agent; the resident pair is incomplete.",
                fix="Both roles are required. Recreate the composer-agent + composer-executor pair.",
            )
        if has_agent:
            if has_executor:
                # Hardened: Docker authority is isolated in the executor; the
                # network-facing agent has none. The proxy, if present, is the
                # agent's read-only path (health/availability).
                seen = agent_installer.readable_secrets(self.compose_config_json() or {}, Path("."))
                if seen:
                    return _result(
                        WARN, "topology",
                        f"composer-agent, which talks to the network, can read {stack_lifecycle.join(seen)}. It never needs "
                        "the secrets file: composer-executor does every deploy.",
                        fix="Run './start.sh check --fix': it hides the file from composer-agent. composer-executor keeps "
                        "reading it.",
                        manual=f"cover {', '.join(seen)} in composer-agent's volumes (docs/executor-hardening.md)",
                    )
                note = (
                    "Hardened topology: composer-executor holds Docker authority and answers "
                    "composer-agent's reads; composer-agent has no Docker access."
                )
                return _result(OK, "topology", note)
            # Legacy-agent: valid and supported (backwards compatible, so this
            # never FAILs), but the network-facing agent still drives Docker
            # directly. A WARN surfaces the fix hint and nudges toward hardening.
            if not has_proxy:
                return _result(
                    WARN,
                    "topology",
                    "Managed by composer-agent. docker-socket-proxy is missing, so the agent cannot drive Docker.",
                    fix="Re-run './start.sh check --fix' or './start.sh agent enable --apply'.",
                )
            return _result(
                WARN,
                "topology",
                "Managed by composer-agent (the agent drives Docker directly through docker-socket-proxy).",
                fix=(
                    "Harden with './start.sh check --fix' (runs executor enable) or "
                    "'./start.sh executor enable --apply': moves Docker authority off the network-facing "
                    "agent into composer-executor and removes docker-socket-proxy. "
                    "See docs/executor-hardening.md."
                ),
            )
        if has_legacy:
            return _result(
                WARN,
                "topology",
                "Legacy composer-updater topology detected.",
                fix="Migrate with './start.sh check --fix' (runs agent enable) or './start.sh agent enable --apply'.",
            )
        return _result(
            FAIL,
            "topology",
            "No Composer service found. Since DjangoLux 1.8.0 the updater hands inline "
            "updates to Composer, so a Composer service is part of the deployment — not "
            "only the deploying machine. This stack has no update path.",
            fix=(
                "Run './start.sh check --fix' to install composer-executor and composer-agent."
            ),
        )

    # Resident roles and the subcommand each must name. Composer 1.3.13+ exits on
    # the flat `agent --flag ...` form, so the service restart-loops.
    RESIDENT_ROLE_COMMANDS = (("composer-agent", "agent"), ("composer-executor", "executor"))

    def _check_resident_commands(self) -> Optional[Dict[str, Any]]:
        """Flag resident services still started with the pre-nested flat command.

        None when the resolved model cannot be read; `compose-config` already
        reports that, and an unknown is not a finding.
        """
        ok, out, _err = self.run_docker_compose(["config", "--format", "json"], timeout=20)
        if not ok:
            return None
        try:
            services = json.loads(out).get("services") or {}
        except (ValueError, AttributeError):
            return None
        stale = []
        for service, role in self.RESIDENT_ROLE_COMMANDS:
            command = (services.get(service) or {}).get("command")
            if isinstance(command, str):
                command = command.split()
            if not isinstance(command, list) or not command or command[0] != role:
                continue
            if len(command) == 1 or str(command[1]).startswith("-"):
                stale.append(service)
        if not stale:
            return _result(OK, "resident-commands", "Resident Composer services use the nested '<role> run' command.")
        return _result(
            FAIL,
            "resident-commands",
            ", ".join(stale) + " still use the flat '<role> --flag' command, which this Composer "
            "rejects, so the service restart-loops and the stack has no update path.",
            fix="Run './start.sh check --fix' to insert the 'run' subcommand.",
        )

    # The switches that make docker-socket-proxy a Docker write path. Any one of
    # them lets a client that reaches the proxy start a privileged container.
    PROXY_WRITE_SWITCHES = ("POST", "EXEC")
    PROXY_BY_HAND = (
        "remove the docker-socket-proxy service (and composer-agent's DOCKER_HOST pointing at it) from the "
        "Compose file by hand: it is outside the generated Composer block, which is all check --fix rewrites"
    )

    def _check_docker_proxy(self) -> Optional[Dict[str, Any]]:
        """FAIL when docker-socket-proxy accepts writes, or is a leftover beside
        composer-executor on DjangoLux 1.18.0 or later (whose stack contract lets only
        composer-executor mount the Docker socket); WARN for that leftover on an older
        DjangoLux. None when there is none, or it is unreadable."""
        if "docker-socket-proxy" not in set(self.services):
            return None
        ok, out, _err = self.run_docker_compose(["config", "--format", "json"], timeout=20)
        if not ok:
            return None
        try:
            proxy = (json.loads(out).get("services") or {}).get("docker-socket-proxy") or {}
        except (ValueError, AttributeError):
            return None
        environment = proxy.get("environment") or {}
        if isinstance(environment, list):
            environment = dict(item.split("=", 1) for item in environment if "=" in item)
        enabled = [
            name for name in self.PROXY_WRITE_SWITCHES
            if str(environment.get(name, "0")).strip().strip("'\"").lower()
            not in {"0", "false", "no", "off", ""}
        ]
        if enabled:
            return self._writable_proxy(enabled)
        if "composer-executor" in set(self.services):
            contract = self._stack_on_dlux(CELERY_DROPPED_FLOOR)
            return _result(
                FAIL if contract else WARN,
                "docker-proxy",
                "docker-socket-proxy lets composer-agent read every container's environment "
                "(database password, SECRET_KEY) and files. composer-agent no longer uses it: "
                "composer-executor answers its Docker reads"
                + (", and only composer-executor may mount the Docker socket." if contract else "."),
                fix=(
                    "Run './start.sh check --fix': it removes the proxy's container and its service "
                    "from the generated Composer block. A proxy outside that block must be removed "
                    "by hand."
                ),
                manual=self.PROXY_BY_HAND,
            )
        return _result(OK, "docker-proxy", "docker-socket-proxy is read-only (POST and EXEC off).")

    def _writable_proxy(self, enabled) -> Dict[str, Any]:
        return _result(
            FAIL,
            "docker-proxy",
            "docker-socket-proxy accepts writes (" + ", ".join(f"{name}=1" for name in enabled)
            + "): anything that reaches it can start a privileged container, which is root "
            "on this host.",
            fix=(
                "Run './start.sh check --fix': it hardens the stack so composer-executor holds "
                "Docker authority and removes the proxy. A proxy outside the generated "
                "Composer block must be edited by hand."
            ),
            manual=self.PROXY_BY_HAND,
        )
