"""Keeps the site's front door up: starts the edge proxy on its own when a deploy left it stopped, so visitors get the maintenance page."""

from pathlib import Path
from typing import List, Tuple

from ..service_selection import scoped_service_list

# Services that front the stack and serve the maintenance page while `web` is down.
EDGE_PROXY_SERVICES = ("caddy", "nginx", "proxy")


class EdgeProxyMixin:
    """Starts the edge proxy when a deploy left it stopped."""

    def edge_proxy_services(self) -> List[str]:
        """The stack's edge proxy services within this run's scope."""
        proxies = [s for s in self.services if s in EDGE_PROXY_SERVICES]
        scoped = scoped_service_list(getattr(self, "up_service", None))
        if scoped:
            proxies = [s for s in proxies if s in scoped]
        return proxies

    def ensure_edge_proxy(self) -> Tuple[List[str], str]:
        """Start the edge proxy on its own when a deploy left it stopped.

        The proxy depends on `web`, so Compose can leave it "Created" when the
        app does not come up, and the site then has no front door at all. Started
        with ``--no-deps`` it serves the maintenance page on 502/503/504 while the
        app is down. Returns ``(started, error)``.
        """
        proxies = self.edge_proxy_services()
        if not proxies:
            return [], ""
        ok, entries, detail = self.get_compose_ps_entries(include_all=True)
        if not ok:
            return [], detail
        running = {
            entry.get("Service")
            for entry in entries
            if str(entry.get("State", "")).lower() == "running"
        }
        stopped = [proxy for proxy in proxies if proxy not in running]
        if not stopped:
            return [], ""
        ok, out, err = self.run_docker_compose(["up", "-d", "--no-deps", *stopped], timeout=120)
        if not ok:
            return [], self.build_failure_detail(out, err)
        return stopped, ""

    @staticmethod
    def maintenance_flag_up() -> bool:
        """Has DjangoLux closed the site for an update? Seen only where the runtime volume is mounted: in the resident pair."""
        return Path("/opt/dlux-runtime/state/maintenance").is_file()

    def keep_site_reachable(self, detail: str) -> str:
        """``detail`` plus what happened to the edge proxy after a failed deploy."""
        proxies = self.edge_proxy_services()
        if not proxies:
            return detail
        started, error = self.ensure_edge_proxy()
        names = ", ".join(proxies)
        if error:
            note = (
                f"The edge proxy ({names}) is not running and could not be started, so "
                f"the site is unreachable:\n{error}"
            )
        else:
            how = "was started on its own and " if started else ""
            note = f"The edge proxy ({names}) {how}is running: " + (
                "every visitor gets the maintenance page until DjangoLux closes the update that is under way. If it stays, "
                "'./start.sh check' says why." if self.maintenance_flag_up()
                else "visitors get the maintenance page whenever web cannot answer."
            )
        return f"{detail}\n\n{note}".strip()
