"""The running composer-agent and composer-executor: their version, the files the agent left behind, and whether they can carry out a DjangoLux update."""

import json
from pathlib import Path
from typing import Any, Dict, List, Optional

from .. import agent_temp, maintenance_migration, stack_lifecycle
from ..agent_installer import version_text
from ..versions import at_least
from .dlux_release import DLUX_COMPOSER_UPDATER_MIN
from .findings import _result, FAIL, OK, WARN


class ResidentPairMixin:
    """Findings about the running resident pair."""

    def _check_agent_temp(self, *, report_ok: bool = False) -> Optional[Dict[str, Any]]:
        """WARN for the wheels an older composer-agent left in its container; None when there is nothing to say."""
        self._agent_temp_services = []
        running = {row["service"]: row["id"] for row in self._container_states()
                   if row.get("state") == "running" and row.get("id")}
        if "composer-agent" not in running:
            return None
        found = agent_temp.leftovers(self.run_command, running["composer-agent"])
        if found is None:
            return None
        count, size = found
        if not count:
            return _result(OK, "agent-temp-files", "composer-agent keeps no leftover wheels.") if report_ok else None
        self._agent_temp_services = [name for name in stack_lifecycle.RESIDENT_SERVICES if name in running]
        return _result(
            WARN,
            "agent-temp-files",
            f"composer-agent holds {count} DjangoLux wheel{'' if count == 1 else 's'} its update checks left in its "
            f"container ({agent_temp.readable(size)}). Composer 1.3.7 to 1.12.5 leaves one on every check, about "
            "0.4 GB a day.",
            fix="Run './start.sh check --fix' on the server: it recreates composer-agent and composer-executor, "
            "which clears them.",
            manual="run './start.sh check --fix' on the server, without --no-recreate",
        )

    def _agent_temp_repair(self, args) -> List[str]:
        """The resident services to recreate for ``agent-temp-files``; none where this run may not."""
        if self._resident_apply(args) or getattr(args, "no_recreate", False):
            return []
        return list(getattr(self, "_agent_temp_services", None) or [])

    # The composer-side loops that can process a DjangoLux package request.
    PACKAGE_LOOP_SERVICES = ("composer-executor", "composer-agent", "composer-updater")

    def _package_loop_service(self) -> Optional[str]:
        services = set(self.services)
        for name in self.PACKAGE_LOOP_SERVICES:
            if name in services:
                return name
        return None

    def _mounts_dlux_runtime(self, service: str) -> Optional[bool]:
        """Does `service` mount the runtime volume? None when it can't be read.

        The package trigger, its ack and the availability report all live on that
        volume; a loop that cannot see it cannot execute an update.
        """
        ok, out, _err = self.run_docker_compose(["config", "--format", "json"], timeout=20)
        if not ok:
            return None
        try:
            model = json.loads(out)
        except ValueError:
            return None
        definition = (model.get("services") or {}).get(service)
        if not isinstance(definition, dict):
            return None
        for mount in definition.get("volumes") or []:
            source = mount.get("source") if isinstance(mount, dict) else str(mount).split(":")[0]
            if str(source or "").endswith("dlux_runtime"):
                return True
        return False

    def _check_dlux_updater_executor(self) -> Dict[str, Any]:
        """Is this stack ready for DjangoLux to hand its updates to Composer?

        DjangoLux 1.8.0 stops performing inline updates in-container: it writes an
        intent file on the runtime volume and Composer stages, verifies, activates
        and health-gates the release from outside the container being swapped —
        which an in-container updater cannot do for a release that stops it from
        starting. 1.9.0 deletes the in-container executor code.

        The `dlux-updater` SERVICE is not retired by any of this, and this check
        never proposes removing it. It also runs `dlux_reconcile` and `migrator`,
        and `web` gates its own start on its health; it is the queue worker that
        writes the hand-off. What 1.9.0 removes lives inside it, not around it.
        """
        if "dlux-updater" not in set(self.services):
            return _result(OK, "dlux-updater-executor",
                           "No in-container DjangoLux update executor.")
        runtime = self._dlux_runtime_version()
        minimum = version_text(DLUX_COMPOSER_UPDATER_MIN)
        if runtime is None:
            return _result(
                WARN, "dlux-updater-executor",
                "A 'dlux-updater' service is present but its DjangoLux version could "
                "not be read, so its update path cannot be classified.",
                fix="Check the service starts, then re-run './start.sh check'.",
            )

        loop = self._package_loop_service()
        if loop is None:
            return _result(
                FAIL, "dlux-updater-executor",
                f"No composer service is running an update loop, so a DjangoLux "
                f"{minimum} package request would never be executed. Composer is a "
                "required service for DjangoLux updates, not an optional companion.",
                fix="Run './start.sh check --fix' to install the Composer services.",
            )
        mounted = self._mounts_dlux_runtime(loop)
        if mounted is False:
            return _result(
                FAIL, "dlux-updater-executor",
                f"'{loop}' does not mount the dlux_runtime volume, so it cannot see "
                "DjangoLux's update requests or publish what is available.",
                fix=(
                    "Add 'dlux_runtime:/opt/dlux-runtime:rw' to that service's volumes, "
                    "then recreate it."
                ),
            )

        if runtime < DLUX_COMPOSER_UPDATER_MIN:
            got = version_text(runtime)
            return _result(
                OK, "dlux-updater-executor",
                f"DjangoLux {got} still updates itself in-container; '{loop}' is ready "
                f"to take over the moment the image ships {minimum} or newer. Nothing "
                "to change now.",
            )
        return _result(
            OK, "dlux-updater-executor",
            f"DjangoLux {version_text(runtime)} hands inline updates to '{loop}'. "
            "The 'dlux-updater' service stays — it also runs dlux_reconcile and "
            "migrator, and web gates its start on it.",
        )

    def _resident_agent_version(self) -> Optional[str]:
        if "composer-agent" not in set(self.services):
            return None
        ok, out, _ = self.run_docker_compose(
            ["exec", "-T", "composer-executor", "cat", "/app/VERSION"], timeout=10
        )
        if ok and out.strip():
            return out.strip().splitlines()[0]
        return None

    def _check_versions(self) -> Dict[str, Any]:
        deployer = self.composer_version
        resident = self._resident_agent_version()
        if resident is None:
            return _result(
                OK,
                "versions",
                f"Deploying composer {deployer}; deployment executor version unavailable (not running or not enrolled).",
            )
        if resident == deployer:
            return _result(OK, "versions", f"Deploying composer and deployment executor both {deployer}.")
        return _result(
            WARN,
            "versions",
            f"Version drift: deploying composer {deployer}, deployment executor {resident}.",
            fix="Run './start.sh agent update' to bring the resident pair to its channel's release."
            if at_least(deployer, resident) else "Run './start.sh update self' to update the deployer.",
        )

    def _agent_running(self) -> bool:
        """Is composer-agent running? Always, where this process runs inside the resident pair."""
        if getattr(self, "resident_check", False) or Path(maintenance_migration.RUNTIME_PAGE_DIR).parents[1].is_dir():
            return True
        return any(
            row["service"] == "composer-agent" and row["state"] == "running" for row in self._container_states()
        )
