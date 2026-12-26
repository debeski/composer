"""The maintenance page: does the proxy show the one composer-agent publishes on the runtime volume, or still the project's own file?"""

from pathlib import Path
from typing import Any, Dict

from .. import maintenance_migration, maintenance_page
from .findings import _result, OK, WARN


class PublishedPageMixin:
    """The maintenance-page finding."""

    MAINTENANCE_AGENT_FLOOR = "1.7.0b1"

    def _published_page_has(self, name: str) -> bool:
        """Whether the page composer-agent published on the runtime volume has ``name``.

        Where this process mounts the runtime volume — composer-agent, which runs
        the Operations panel's check and apply — it reads the file: the read-only
        socket proxy refuses ``exec`` there, which made every panel check report a
        published page as missing. On the host, composer-agent is asked.
        """
        page_dir = Path(maintenance_migration.RUNTIME_PAGE_DIR)
        if page_dir.parents[1].is_dir():
            return (page_dir / name).is_file()
        ok, _out, _err = self.run_docker_compose(
            ["exec", "-T", "composer-executor", "test", "-f", f"{page_dir}/{name}"],
            timeout=10,
        )
        return ok

    def _maintenance_page_published(self) -> bool:
        return self._published_page_has("index.html")

    def _check_maintenance_page(self) -> Dict[str, Any]:
        """Composer publishes the page (stack schema 3); a legacy stack still serves
        the project's ``.proxy/maintenance.html`` and is migrated by ``check --fix``."""
        migration = maintenance_migration.inspect(Path("."), self._maintenance_compose_files())
        if migration["legacy"]:
            return _result(
                WARN,
                "maintenance-page",
                "The proxy serves the project's .proxy/maintenance.html ("
                + ", ".join(sorted(migration["files"]))
                + "); since Composer 1.7 composer-agent publishes the page on the runtime volume.",
                fix="Run './start.sh check --fix' to move it; a customised page is kept as the "
                ".proxy/maintenance/ override. The resident agent must be Composer 1.7+ "
                "('./start.sh agent update' first).",
            )
        if "composer-agent" not in set(self.services):
            return _result(OK, "maintenance-page", "No composer-agent in this stack; nothing publishes a page.")
        if not self._agent_running():
            return _result(
                OK, "maintenance-page",
                "composer-agent is not running; it publishes the maintenance page when it starts ('./start.sh').",
            )
        if not self._maintenance_page_published():
            return _result(
                WARN,
                "maintenance-page",
                "The maintenance page is not published on the runtime volume, so the proxy has none to show.",
                fix="Run './start.sh check --fix' (or restart composer-agent, which publishes it on start).",
            )
        if (Path(".") / maintenance_page.OVERRIDE).is_dir():
            if not self._published_page_has(maintenance_page.CUSTOM_MARKER):
                return _result(
                    WARN,
                    "maintenance-page",
                    f"{maintenance_page.OVERRIDE}/ exists but the published page is still Composer's own.",
                    fix="Run './start.sh check --fix' to publish the project page.",
                )
            return _result(OK, "maintenance-page", f"Serving the project page from {maintenance_page.OVERRIDE}/.")
        return _result(OK, "maintenance-page", "Served from the runtime volume, published by composer-agent.")
