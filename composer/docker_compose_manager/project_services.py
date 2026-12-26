"""What the Compose files define: the resolved configuration, the services in this run's scope, and the ones that apply migrations."""

import json
from typing import List, Optional, Tuple

from ..constants import SERVICE_NOT_SEEN


class ProjectServicesMixin:
    """Reads the project's services from its Compose files."""

    def compose_config_json(self) -> Optional[dict]:
        """Resolved compose config, or None if it cannot be read or parsed.

        Interpolated and merged across every active file, so callers see one
        view of a service instead of reconciling overrides themselves.
        """
        ok, out, err = self.run_docker_compose(
            ["config", "--format", "json"], timeout=20
        )
        if not ok:
            self.last_runtime_diagnostic = self.build_failure_detail(out, err)
            return None
        try:
            parsed = json.loads(out)
        except (ValueError, TypeError):
            return None
        return parsed if isinstance(parsed, dict) else None

    def _defined_services(self) -> Tuple[bool, List[str], str]:
        """``(ok, services, failure detail)`` the Compose files define.

        Read without the runtime override: it only adds environment to services,
        so it never defines one, and a stale one would make Compose reject the
        project.
        """
        self._runtime_override_paused = True
        try:
            ok, out, err = self.run_docker_compose(["config", "--services"], timeout=10)
        finally:
            self._runtime_override_paused = False
        if not ok:
            return False, [], self.build_failure_detail(out, err)
        return True, [s for s in out.splitlines() if s], ""

    def _select_services(self, defined: List[str], exclude: bool = True) -> List[str]:
        """The defined services Composer watches: ``monitored_services`` minus ``exclude_services``."""
        excluded = set(getattr(self, "exclude_services", []) or []) if exclude else set()
        monitored = set(getattr(self, "monitored_services", []) or [])
        if monitored:
            defined = [service for service in defined if service in monitored]
        return [s for s in defined if s not in excluded]

    def discover_services(self, silent: bool = False) -> bool:
        ok, discovered, detail = self._defined_services()
        if not ok:
            if not silent:
                self.last_runtime_diagnostic = detail
            return False
        self.services = self._select_services(discovered)
        excluded = set(getattr(self, "exclude_services", []) or [])
        self.all_excluded = bool(excluded and not self.services and self._select_services(discovered, exclude=False))
        if self.all_excluded:
            self.last_runtime_diagnostic = (
                "No compose services remain after COMPOSER_EXCLUDE_SERVICES="
                + ",".join(sorted(excluded))
            )
            return False
        self.service_state = {s: SERVICE_NOT_SEEN for s in self.services}
        if not self.sync_runtime_compose_override():
            return False
        self.last_runtime_diagnostic = ""
        return True

    def migration_applier_services(self) -> List[str]:
        """Services whose `pre_start` applies DjangoLux migrations."""
        config = self.compose_config_json()
        if not isinstance(config, dict):
            return []
        appliers = []
        for name, definition in (config.get("services") or {}).items():
            for hook in (definition or {}).get("pre_start") or []:
                command = (hook or {}).get("command")
                if isinstance(command, list):
                    command = " ".join(str(part) for part in command)
                text = str(command or "")
                if "migrator" in text or "migrate" in text:
                    appliers.append(name)
                    break
        return appliers
