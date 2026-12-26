"""Lets a running proxy read its configuration file again, and knows which proxy still runs an older one."""

import hashlib
from pathlib import Path
from typing import Any, Dict, List, Tuple

from .. import maintenance_migration, stack_lifecycle
from ..proxy_cleanup import PROXY_ROUTE_FILES


class ProxyReloadMixin:
    def _note_restarted(self, services) -> None:
        """A repair restarted these: the lifecycle step waits for them, and still recreates one whose definition changed."""
        self._fix_restarted = set(getattr(self, "_fix_restarted", None) or ()) | set(services)

    @staticmethod
    def _proxy_files(model) -> Dict[str, str]:
        """``{proxy: digest}`` of the project's configuration file for it. Its definition does not say when that changes.

        Not only for a mount of that one file: a stack may mount the whole folder.
        """
        services = (model or {}).get("services") or {}
        found: Dict[str, str] = {}
        for name, kind in sorted(PROXY_ROUTE_FILES.items()):
            if kind in services:
                try:
                    found[kind] = found.get(kind, "") + hashlib.sha256(Path(name).read_bytes()).hexdigest()
                except OSError:
                    continue
        return found

    def _note_loaded(self, services) -> None:
        """These proxies run their file as it is now."""
        now = self._proxy_files(self.compose_config_json()) if services else {}
        loaded = dict(getattr(self, "_fix_loaded", None) or {})
        loaded.update({name: now[name] for name in services if name in now})
        self._fix_loaded = loaded

    def _stale_proxies(self, baseline: Dict[str, Any], after: Dict[str, Any]) -> set:
        """Proxies whose file changed since they loaded it."""
        loaded = {**(baseline.get("proxy_files") or {}), **(getattr(self, "_fix_loaded", None) or {})}
        return {name for name, digest in self._proxy_files(after).items() if loaded.get(name, digest) != digest}

    def _runs_its_definition(self, service: str) -> bool:
        """Whether every container of ``service`` was created from the Compose definition as it is now.

        Compose's own fingerprint. An edit nobody deployed yet, a mount or a variable the file already uses, is
        missing in the container, and with the new file it would not start again. Not knowing counts as no.
        """
        ok, out, _ = self.run_docker_compose(["ps", "-q", service], timeout=15)
        containers = (out or "").split() if ok else []
        ok, out, _ = self.run_docker_compose(["config", "--hash", service], timeout=15)
        wanted = (out or "").split()[-1:] if ok else []
        if not containers or not wanted:
            return False
        ok, out, _ = self.run_command(
            ["docker", "inspect", "--format", '{{ index .Config.Labels "com.docker.compose.config-hash" }}', *containers],
            timeout=15,
        )
        return bool(ok) and set((out or "").split()) == set(wanted) and len((out or "").split()) == len(containers)

    def _restart_proxies(self, services=None) -> Tuple[List[str], List[str], str]:
        """``(restarted, outdated, why not)``: let running proxies read their file, on the container and image they have.

        Never a recreate: that would also deploy an image pulled meanwhile. A container that is ``outdated``, older than
        its Compose definition, is left as it is: the end of the run recreates it. ``services`` defaults to every
        running proxy with a file of the project, for the stored-files repair, which waits neither for the end of the
        run nor for ``--no-recreate``.
        """
        with self._deployment_environment():
            if services is None:
                live = {row["service"] for row in self._container_states() if row.get("state") in stack_lifecycle.LIVE_STATES}
                services = sorted(set(self._proxy_files(self.compose_config_json())) & live)
            outdated = [service for service in services if not self._runs_its_definition(service)]
            restarted: List[str] = []
            trouble = ""
            for service in services:
                if service in outdated:
                    continue
                ok, out, err = self.run_docker_compose(["restart", "--no-deps", service], timeout=120)
                if not ok:
                    detail = (str(err or out or "").strip().splitlines() or ["no reason given"])[-1][:300]
                    trouble = (f"{service} still runs its old configuration: it could not be restarted ({detail}). Run "
                               f"'./start.sh restart {service}'.")
                    break
                restarted.append(service)
            self._note_loaded(restarted)
        self._note_restarted(restarted)
        self._fix_outdated = set(getattr(self, "_fix_outdated", None) or ()) | set(outdated)
        return restarted, outdated, trouble

    def _retire_page(self, on_old_definition) -> None:
        """Move the old maintenance page away, unless a running proxy of ``on_old_definition`` may still mount it."""
        if getattr(self, "_fix_retire_page", False) and not set(on_old_definition) & {"caddy", "nginx"}:
            maintenance_migration.retire_page(Path(".").resolve())
