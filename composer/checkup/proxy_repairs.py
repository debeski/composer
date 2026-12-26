"""Repairs of what the proxy serves: the maintenance page, stored files, trusted front proxies, HTTPS, and the routes of retired services.

Each repair has its words for the confirmation (``_explain_``) and its work (``_apply_``) side by side:
the first is a promise about the second.
"""

from pathlib import Path
from typing import Any, Dict, List

from .. import edge, front_proxy, maintenance_migration, maintenance_page, media_migration, send_files, stack_cleanup
from ..agent_installer import version_text
from ..container_names import container_flags
from ..dlux_runtime_access import self_image
from ..maintenance_cli import DEFAULT_RUNTIME_ROOT
from ..stack_cleanup import StackCleanupError
from ..versions import at_least
from .findings import _result, FAIL, OK, WARN


class ProxyRepairsMixin:
    def _explain_maintenance_page(self, plan: Dict[str, Any], consequences: List[str]) -> None:
        maintenance_legacy = plan["maintenance_legacy"]
        maintenance_unpublished = plan["maintenance_unpublished"]
        if maintenance_legacy:
            consequences.append(
                "Move the maintenance page to Composer: rewrite the proxy config to serve it from "
                "the runtime volume, drop the .proxy/maintenance.html mount, keep a customised page "
                "as .proxy/maintenance/, publish it through composer-agent."
            )
        if maintenance_unpublished:
            consequences.append("Publish the maintenance page through composer-agent.")

    def _publish_page(self) -> bool:
        """Publish the maintenance page from this Composer onto the runtime volume; True for the project's own page.

        For a composer-agent older than the page: it is replaced at the end of this very run, and waiting for that
        took a second one.
        """
        volume = self.runtime_volume()
        if not volume:
            raise StackCleanupError("The stack has no runtime volume to publish the maintenance page on.")
        override = Path(maintenance_page.OVERRIDE).resolve()
        argv = ["docker", "run", "--rm", "--pull", "never", "--network", "none", "-v", f"{volume}:{DEFAULT_RUNTIME_ROOT}"]
        publish = ["maintenance", "publish"]
        if Path(maintenance_page.OVERRIDE).is_dir():
            try:
                maintenance_page.read_override(Path(maintenance_page.OVERRIDE), Path("."))  # as composer-agent judges it
            except maintenance_page.OverrideRefused as exc:
                raise StackCleanupError(str(exc)) from exc
            argv += ["-v", f"{override}:/project-page:ro"]
            publish += ["--override", "/project-page"]
        ok, out, err = self.run_command(
            [*argv, *container_flags("maintenance-page"), self_image(self.run_command), *publish], timeout=60,
        )
        if not ok:
            raise StackCleanupError(f"Could not publish the maintenance page: {(err or out).strip()[:300]}")
        return override.is_dir()

    def _apply_maintenance_page(self, plan: Dict[str, Any], fixes: List[Dict[str, Any]]) -> None:
        """The proxy moves to the page composer-agent publishes, or the page is only published."""
        maintenance_legacy = plan["maintenance_legacy"]
        maintenance_unpublished = plan["maintenance_unpublished"]
        if (maintenance_legacy or maintenance_unpublished) and not self._agent_running():
            fixes.append(_result(
                WARN, "fix:maintenance-page",
                "composer-agent is not running, so it cannot publish the maintenance page now"
                + (" and the proxy was not moved over to it" if maintenance_legacy else "")
                + ". Run './start.sh'"
                + (", then './start.sh check --fix' to move the proxy to the published page." if maintenance_legacy
                   else ": composer-agent publishes the page when it starts."),
            ))
        elif maintenance_legacy:
            agent_version = self._resident_agent_version()
            current = bool(agent_version) and at_least(agent_version, self.MAINTENANCE_AGENT_FLOOR)
            if not current and not self.runtime_volume():
                fixes.append(
                    _result(
                        FAIL,
                        "fix:maintenance-page",
                        f"composer-agent is {agent_version or 'not running'}; publishing the maintenance page "
                        f"needs {self.MAINTENANCE_AGENT_FLOOR}+. Run './start.sh agent update', then "
                        "'./start.sh check --fix' again.",
                    )
                )
            else:
                try:
                    outcome = maintenance_migration.migrate(
                        ".",
                        self._maintenance_compose_files(),
                        environment=self._compose_env_with_secrets(),
                        recreate=False,
                        publisher=None if current else self._publish_page,
                    )
                    self._fix_retire_page = True
                    detail = f"Migrated {', '.join(outcome['files'])}"
                    if outcome["override"]:
                        detail += f"; kept the customised page as {outcome['override']}"
                    fixes.append(_result(OK, "fix:maintenance-page", f"{detail}. Backup: {outcome['backup_root']}"))
                except (OSError, StackCleanupError) as exc:
                    fixes.append(_result(FAIL, "fix:maintenance-page", str(exc)))
        elif maintenance_unpublished:
            agent_version = self._resident_agent_version()
            old_agent = bool(agent_version) and not at_least(agent_version, self.MAINTENANCE_AGENT_FLOOR)
            try:
                project_page = self._publish_page() if old_agent else maintenance_migration.publish_through_agent(
                    Path(".").resolve(),
                    [Path(c).resolve() for c in self._maintenance_compose_files()],
                    self.build_compose_env(),
                )
                fixes.append(
                    _result(
                        OK,
                        "fix:maintenance-page",
                        f"Published the project page from {maintenance_page.OVERRIDE}/." if project_page
                        else "Published the maintenance page.",
                    )
                )
            except StackCleanupError as exc:
                fixes.append(_result(FAIL, "fix:maintenance-page", str(exc)))

    def _explain_stored_files(self, plan: Dict[str, Any], consequences: List[str]) -> None:
        media_exposed = plan["media_exposed"]
        media_headers = plan.get("media_headers") or []
        if media_exposed:
            consequences.append(
                "SECURITY: make stored files private (DjangoLux stack schema 4). The proxy will serve only "
                "media/public/, branding and managed images and fonts to everyone, and ask DjangoLux before "
                "serving any other /media/ file. Uploads your site shows to signed-out visitors (product "
                "photos, for example) must first be listed in DLUX_PUBLIC_MEDIA or moved under media/public/. "
                "The proxy config is validated, archived under .xclude/composer-check/ and the proxy restarted at once."
            )
        if media_headers and not media_exposed:
            consequences.append(
                "SECURITY: serve stored files so an upload never runs as this site: add nosniff, a sandboxing "
                "Content-Security-Policy and Content-Disposition: attachment (raster images and PDF stay inline) to "
                "the /media/ routes, and the maintenance page's Content-Security-Policy, in "
                + ", ".join(media_headers)
                + ". The proxy config is validated, archived under .xclude/composer-check/ and the proxy restarted at once."
            )

    def _apply_stored_files(self, plan: Dict[str, Any], fixes: List[Dict[str, Any]]) -> None:
        """Stored files go through the app's access check, or only get their headers."""
        media_exposed = plan["media_exposed"]
        media_headers = plan.get("media_headers") or []
        if media_exposed or media_headers:
            running = self._running_dlux_version() if media_exposed else None
            if media_exposed and (running is None or tuple(running) < media_migration.MEDIA_ACCESS_FLOOR):
                fixes.append(
                    _result(
                        FAIL,
                        "fix:stored-files",
                        f"DjangoLux {version_text(running) if running else 'version unknown'} has no "
                        "media access check, so switching the proxy now would refuse every private file. "
                        + self._stored_files_way_out(),
                    )
                )
            else:
                try:
                    outcome = media_migration.migrate(
                        ".", self._maintenance_compose_files(), environment=self._compose_env_with_secrets(), recreate=False
                    )
                    detail = (
                        f"Made stored files private: {', '.join(outcome['files'])}" if media_exposed
                        else f"Added the stored-file serving headers: {', '.join(outcome['files'])}"
                    )
                    restarted, left, trouble = self._restart_proxies()
                    self._fix_exposed = set(left)
                    if restarted:
                        detail += f"; restarted {', '.join(restarted)}"
                    if left and not trouble:
                        detail += f"; {', '.join(left)} reads it once it is recreated"
                    if trouble:
                        entry = _result(FAIL, "fix:stored-files", f"{detail}. {trouble}")
                        self._fix_unread = (entry, f"{detail}. Backup: {outcome['backup_root']}")
                        fixes.append(entry)
                        return
                    fixes.append(_result(OK, "fix:stored-files", f"{detail}. Backup: {outcome['backup_root']}"))
                except (OSError, StackCleanupError) as exc:
                    fixes.append(_result(FAIL, "fix:stored-files", str(exc)))

    def _settle_stored_files(self, results: List[Dict[str, Any]]) -> None:
        """A proxy that would not restart, and that the end of the same run recreated, has read its file after all."""
        entry, message = getattr(self, "_fix_unread", None) or (None, "")
        if entry and any(result.get("name") == "stored-files" and result.get("level") != FAIL for result in results):
            entry.update(level=OK, message=message)

    def _explain_front_proxy(self, plan: Dict[str, Any], consequences: List[str]) -> None:
        front_proxy_files = plan["front_proxy_files"]
        if front_proxy_files:
            consequences.append(
                "Let DLUX_FRONT_PROXY in the secrets file choose the front proxies Caddy trusts ("
                + ", ".join(front_proxy_files)
                + "). Left unset, Caddy keeps trusting every private network. The Compose and Caddy "
                "configuration is validated, the originals archived under .xclude/composer-check/."
            )

    def _apply_front_proxy(self, plan: Dict[str, Any], fixes: List[Dict[str, Any]]) -> None:
        """Caddy reads its trusted front proxies from DLUX_FRONT_PROXY."""
        front_proxy_files = plan["front_proxy_files"]
        if front_proxy_files:
            try:
                outcome = front_proxy.migrate(
                    ".", self._maintenance_compose_files(), environment=self._compose_env_with_secrets(), recreate=False
                )
                detail = f"Caddy reads its trusted front proxies from DLUX_FRONT_PROXY: {', '.join(outcome['files'])}"
                if outcome["notes"]:
                    detail += ". " + " ".join(outcome["notes"])
                fixes.append(_result(OK, "fix:front-proxy", f"{detail}. Backup: {outcome['backup_root']}"))
            except (OSError, StackCleanupError) as exc:
                fixes.append(_result(FAIL, "fix:front-proxy", str(exc)))

    def _explain_proxy_routes(self, plan: Dict[str, Any], consequences: List[str]) -> None:
        proxy_routes = plan["proxy_routes"]
        if proxy_routes:
            consequences.append(
                "Archive, validate, and remove pgAdmin routes from: "
                + ", ".join(proxy_routes)
                + "."
            )
            consequences.append(
                "Reload the active proxy, or restart only Nginx when its live "
                "configuration is generated from a template."
            )

    def _explain_retired_services(self, plan: Dict[str, Any], consequences: List[str]) -> None:
        obsolete = plan["obsolete"]
        if obsolete:
            consequences.append(
                "Remove Compose service definitions: "
                + ", ".join(obsolete)
                + " (named volumes and stored data are kept)."
            )
            consequences.append(
                "Stop and remove only those obsolete service containers."
            )

    def _apply_retired_services(self, plan: Dict[str, Any], fixes: List[Dict[str, Any]]) -> bool:
        """Obsolete services and their proxy routes go together. False when that failed: nothing after it runs."""
        obsolete = plan["obsolete"]
        proxy_routes = plan["proxy_routes"]
        if obsolete or proxy_routes:
            environment = self.build_compose_env()
            for candidate in self.plaintext_env_candidates():
                try:
                    environment.update(self.parse_env_file(candidate))
                    break
                except (OSError, ValueError):
                    continue
            try:
                outcome = stack_cleanup.remove_obsolete_services(
                    ".",
                    self.active_compose_files,
                    environment=environment,
                    # Only what the operator confirmed: a service behind an inactive profile is not in the plan.
                    services=obsolete,
                    takes_its_file=lambda proxy: self._takes_its_file(proxy)[0] is not False,
                )
                self._fix_outdated = set(getattr(self, "_fix_outdated", None) or ()) | set(outcome.get("proxy_services_left") or ())
                not_found = sorted(set(obsolete) - set(outcome["removed_services"]))
                if not_found:
                    raise StackCleanupError(
                        "Could not locate removable service blocks for: "
                        + ", ".join(not_found)
                    )
                self._note_loaded([*outcome["proxy_services_reloaded"], *outcome["proxy_services_restarted"]])
                changes = []
                if outcome["removed_services"]:
                    changes.append(
                        "removed "
                        + ", ".join(outcome["removed_services"])
                        + " service definitions and containers"
                    )
                if outcome["proxy_files"]:
                    changes.append(
                        "removed pgAdmin routes from "
                        + ", ".join(outcome["proxy_files"])
                    )
                if outcome["proxy_services_reloaded"]:
                    changes.append(
                        "reloaded " + ", ".join(outcome["proxy_services_reloaded"])
                    )
                if outcome["proxy_services_restarted"]:
                    changes.append(
                        "restarted " + ", ".join(outcome["proxy_services_restarted"])
                    )
                if outcome.get("proxy_services_left"):
                    changes.append(f"{', '.join(outcome['proxy_services_left'])} reads it once it is recreated")
                fixes.append(
                    _result(
                        OK,
                        "fix:obsolete-stack",
                        "; ".join(changes)
                        + "; post-fix checks passed. Backup: "
                        + (outcome.get("backup_root") or "n/a"),
                    )
                )
            except StackCleanupError as exc:
                fixes.append(_result(FAIL, "fix:obsolete-stack", f"Cleanup failed: {exc}"))
                return False
        return True

    def _explain_https(self, plan: Dict[str, Any], consequences: List[str]) -> None:
        if plan.get("https_files"):
            consequences.append(
                f"Set up Caddy for CADDY_HTTPS and CADDY_BIND as the secrets file says ({', '.join(plan['https_files'])}): "
                "its ports, and with HTTPS port 443, the certificate switch and .proxy/sites/. The Compose and Caddy "
                "configuration is validated, the originals archived under .xclude/composer-check/. Recreating caddy "
                "fails when another program holds the port."
            )

    def _apply_https(self, plan: Dict[str, Any], fixes: List[Dict[str, Any]]) -> None:
        """Caddy follows CADDY_HTTPS and CADDY_BIND."""
        if plan.get("https_files"):
            try:
                # After front-proxy, which brings the global block to the form this step knows.
                outcome = edge.migrate(".", self._maintenance_compose_files(), self._compose_env_with_secrets(), recreate=False)
                if outcome["applied"]:
                    detail = f"Caddy follows CADDY_HTTPS and CADDY_BIND: {', '.join(outcome['files'])}"
                    fixes.append(_result(OK, "fix:https", f"{detail}. Backup: {outcome['backup_root']}"))
            except (OSError, ValueError, StackCleanupError) as exc:
                fixes.append(_result(FAIL, "fix:https", str(exc)))

    def _explain_send_files(self, plan: Dict[str, Any], consequences: List[str]) -> None:
        if plan.get("send_files"):
            consequences.append(
                f"Let the proxy send the stored files DjangoLux approves ({', '.join(plan['send_files'])}; stack "
                "schema 6), so a slow download no longer holds one of the app's few threads. Who may open a file does "
                "not change. The proxy config is validated and archived under .xclude/composer-check/."
            )

    def _apply_send_files(self, plan: Dict[str, Any], fixes: List[Dict[str, Any]]) -> None:
        """The proxy sends the files DjangoLux approves (stack schema 6)."""
        if plan.get("send_files"):
            try:
                # Last schema step: it reads the layout the steps above left.
                outcome = send_files.migrate(
                    ".", self._maintenance_compose_files(), environment=self._compose_env_with_secrets(), recreate=False
                )
                if outcome["applied"]:
                    detail = f"The proxy sends the stored files DjangoLux approves: {', '.join(outcome['files'])}"
                    fixes.append(_result(OK, "fix:send-files", f"{detail}. Backup: {outcome['backup_root']}"))
            except (OSError, StackCleanupError) as exc:
                fixes.append(_result(FAIL, "fix:send-files", str(exc)))
