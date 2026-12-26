"""What `check --fix` would change in what the proxy serves. Reads only."""

from pathlib import Path
from typing import Any, Dict, List

from .. import edge, front_proxy, maintenance_migration, media_migration, send_files
from ..stack_cleanup import StackCleanupError
from .findings import _result, WARN


class ProxyPlanMixin:
    def _plan_maintenance_page(self, results: List[Dict[str, Any]]) -> Dict[str, bool]:
        maintenance_legacy = maintenance_migration.inspect(
            Path("."), self._maintenance_compose_files()
        )["legacy"]
        maintenance_unpublished = not maintenance_legacy and any(
            result.get("name") == "maintenance-page" and result.get("level") == WARN for result in results
        )
        return {"maintenance_legacy": maintenance_legacy, "maintenance_unpublished": maintenance_unpublished}

    def _plan_stored_files(self) -> Dict[str, Any]:
        media_state = media_migration.inspect(Path("."), self._maintenance_compose_files())
        return {"media_exposed": bool(media_state["rewritable"]), "media_headers": media_state["hardenable"]}

    def _plan_front_proxy(self, fixes: List[Dict[str, Any]]) -> List[str]:
        try:
            front_proxy_files = front_proxy.inspect(
                Path("."), self._maintenance_compose_files(), self.build_compose_env()
            )["files"]
        except OSError:
            front_proxy_files = []
        front_proxy_blocked = front_proxy.blocked_reason(Path("."), self.build_compose_env()) if front_proxy_files else ""
        if front_proxy_blocked:
            fixes.append(_result(WARN, "front-proxy", front_proxy_blocked))
            front_proxy_files = []
        return front_proxy_files

    def _plan_https(self) -> List[str]:
        try:
            return edge.inspect(".", self._maintenance_compose_files(), self._compose_env_with_secrets())["files"]
        except (OSError, ValueError):
            return []

    def _plan_send_files(self, fixes: List[Dict[str, Any]]) -> List[str]:
        try:
            sending = (
                [] if getattr(self, "_invalid_compose_stamp", None)
                else send_files.preview(".", self._maintenance_compose_files())["files"]
            )
            # Asked last: reading the release can take a throwaway container.
            if sending and not self._stack_on_dlux(send_files.FLOOR):
                sending = []
        except (OSError, ValueError, StackCleanupError) as exc:
            sending = []
            fixes.append(_result(WARN, "send-files", f"Cannot plan the proxy's file route: {exc}"))
        return sending
