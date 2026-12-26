"""Every finding of `check`, in the order of the report, and which of them are read again after a repair. A new check goes into both lists."""

from typing import Any, Dict, List, Optional

from .findings import FAIL, WARN


class DiagnosisMixin:
    def _diagnose(self, args) -> List[Dict[str, Any]]:
        """All findings, in order. The order is more than the report's: the repair plan reads what some checks
        leave on ``self``, and what needs the services waits until ``_check_compose_parses`` has found them.
        A check that has nothing to say answers None and is left out.
        """
        results = [finding for finding in self._project_findings() if finding is not None]
        if self.services:
            for group in (
                self._topology_findings(), self._proxy_findings(), self._setting_findings(),
                self._app_findings(args), self._running_findings(args),
            ):
                results.extend(finding for finding in group if finding is not None)
        return results

    def _project_findings(self) -> List[Any]:
        """Docker, the project's own files, and the Composer release they name."""
        return [
            *self._check_docker(),
            self._check_compose_files(),
            self._check_file_encoding(),
            self._check_compose_parses(),
            self._check_project_name(),
            self._check_secrets(),
            self._check_secret_quotes(),
            *self._check_wrappers(),
            self._check_stack_owners(),
            self._check_composer_channel(),
        ]

    def _topology_findings(self) -> List[Any]:
        """Which services there are, who may reach Docker, and what an older stack left behind."""
        return [
            self._check_required_vars(),
            self._check_topology(),
            self._check_resident_commands(),
            self._check_docker_proxy(),
            self._check_removed_services(),
            self._check_orphan_containers(),
            self._check_agent_temp(),
            self._check_dlux_updater_executor(),
        ]

    def _proxy_findings(self) -> List[Any]:
        """What visitors reach, and the schema and line endings of the files that say so."""
        return [
            self._check_proxy_routes(),
            self._check_stack_schema(),
            self._check_line_endings(),
            self._check_proxy_config(),
            self._check_maintenance_page(),
            self._check_stored_files(),
            self._check_send_files(),
            self._check_fetch_metadata(),
            self._check_https(),
            self._check_front_proxy(),
        ]

    def _setting_findings(self) -> List[Any]:
        """The values the secrets file brings, and whether they reach the services that need them."""
        return [
            self._check_relay_env(),
            self._check_relay_version(),
            self._check_registry_login(),
            self._check_update_policy(),
            self._check_dlux_key(),
            self._check_signin_env(),
            self._check_admin_pass(),
            self._check_admin_pass_default(),
            self._check_postgres_password(),
            self._check_redis_persistence(),
        ]

    def _app_findings(self, args) -> List[Any]:
        """The app image: its access to the data, its DjangoLux and Django, and the services that run it."""
        return [
            self._check_app_permissions(deep=bool(args.deep or args.fix)),
            self._check_task_worker(),
            self._check_old_dlux(),
            self._check_image_floor(),
            self._check_django_advisories(),
            self._check_scaffold_drift(),
            self._check_celery(),
        ]

    def _running_findings(self, args) -> List[Any]:
        """The containers as they run now, and with --deep what the app says of itself."""
        return [
            self._check_service_states(),
            self._check_site_closed(),
            self._check_redis_aof(),
            self._check_pending_recreate(),
            self._check_versions(),
            self._run_deep(args.deep_service, args.deep_command) if args.deep else None,
        ]

    def _registry_login_after_fix(self, results: List[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
        """``registry-login`` read again. The registry gets the login only once the repair passed it on, and
        its refusal then is news, not something this run broke: it warns here, and the next `check` fails on it."""
        found = self._check_registry_login()
        failed = any(result.get("name") == "registry-login" and result.get("level") == FAIL for result in results)
        if found is not None and found["level"] == FAIL and not failed:
            return {**found, "level": WARN}
        return found

    def _recheck_after_fix(self, results: List[Dict[str, Any]]) -> None:
        """Report, in place, what the repairs changed as it now stands.

        A repaired FAIL must not fail the run. After a confirmed run every check a
        repair can change is read again, whatever it said before (a removed
        docker-socket-proxy, a restamped schema, a dropped service's count, an
        updated wrapper), so the report and the summary say what stands now rather
        than what was. A check that no longer reports because the run removed its
        service leaves the report, as it would from a fresh `check`.
        """
        rechecks = {
            "resident-commands": self._check_resident_commands,
            "docker-proxy": self._check_docker_proxy,
            # A successful fix:stored-files must not leave the stale SECURITY
            # FAIL behind, or `check --fix` exits 1 after fixing it.
            "stored-files": self._check_stored_files,
            "send-files": self._check_send_files,
            "app-permissions": lambda: self._check_app_permissions(deep=True),
            "stack-schema": self._check_stack_schema,
            "task-worker": self._check_task_worker,
            "image-floor": self._check_image_floor,
            "proxy-config": self._check_proxy_config,
            "services": self._check_service_states,
            "site-closed": lambda: self._check_site_closed(fresh=True),
            "redis-aof-corrupt": lambda: self._check_redis_aof(report_ok=True),
            "redis-persistence": self._check_redis_persistence,
        }
        always = ("app-permissions", "redis-persistence")
        confirmed = bool(getattr(self, "_fix_confirmed", False))
        refreshed = {
            "front-proxy": self._check_front_proxy,
            "update-policy": self._check_update_policy,
            "dlux-key": self._check_dlux_key,
            "signin-env": self._check_signin_env,
            "https": self._check_https,
            "relay-env": self._check_relay_env,
            "registry-login": lambda: self._registry_login_after_fix(results),
            "removed-services": self._check_removed_services,
            "orphan-containers": self._check_orphan_containers,
            "agent-temp-files": lambda: self._check_agent_temp(report_ok=True),
            "proxy-routes": self._check_proxy_routes,
            "topology": self._check_topology,
            "compose-config": self._check_compose_parses,
            "celery": self._check_celery,
            "admin-pass": self._check_admin_pass,
            "admin-pass-default": self._check_admin_pass_default,
            "scaffold-drift": self._check_scaffold_drift,
            "maintenance-page": self._check_maintenance_page,
            "dlux-updater-executor": self._check_dlux_updater_executor,
            "stack-file-owner": self._check_stack_owners,
            # The lifecycle step may have just recreated the resident pair on the pinned release.
            "composer-channel": self._check_composer_channel,
            "versions": self._check_versions,
            "dlux-age": self._check_old_dlux,
        } if confirmed else {}
        # Checks that report only while there is something to repair: no answer means repaired.
        cleared = ("admin-pass-default", "dlux-age", "scaffold-drift", "site-closed")
        wrappers_now = {entry["name"]: entry for entry in self._check_wrappers()} if confirmed else {}
        # The service whose removal leaves a check with nothing to report.
        subject = {"docker-proxy": "docker-socket-proxy", "celery": "celery"}
        current = []
        for result in results:
            name, level = result.get("name"), result.get("level")
            if name in wrappers_now:
                current.append(wrappers_now[name])
                continue
            if name in rechecks and (level == FAIL or name in always or confirmed):
                check = rechecks[name]
            elif name in refreshed:
                check = refreshed[name]
            else:
                current.append(result)
                continue
            rechecked = check()
            if rechecked is not None:
                current.append(rechecked)
            elif not confirmed or not (
                name in cleared or (name in subject and subject[name] not in set(self.services))
            ):
                current.append(result)
        results[:] = current
        if confirmed and self.services:
            # The lifecycle step may have replaced the containers a record named, or left new ones behind.
            pending = self._check_pending_recreate()
            results[:] = [result for result in results if result.get("name") != "pending-recreate"]
            if pending is not None:
                at = next((i for i, r in enumerate(results) if r.get("name") == "versions"), len(results))
                results.insert(at, pending)
