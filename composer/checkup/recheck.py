"""Reads the findings again after the repairs, so the report says what stands now."""

from typing import Any, Dict, List

from .findings import FAIL


class RecheckMixin:
    """The second reading after check --fix."""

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
            "stored-files": self._check_media_privacy,
            "send-files": self._check_send_files,
            "app-permissions": lambda: self._check_app_permissions(deep=True),
            "stack-schema": self._check_stack_schema,
            "task-worker": self._check_task_worker,
            "image-floor": self._check_image_floor,
            "proxy-config": self._check_proxy_config,
            "services": self._check_service_states,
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
            "stack-file-owner": self._check_stack_owners,
            # The lifecycle step may have just recreated the resident pair on the pinned release.
            "composer-channel": self._check_composer_channel,
            "versions": self._check_versions,
        } if confirmed else {}
        # Checks that report only while there is something to repair: no answer means repaired.
        cleared = ("admin-pass-default", "scaffold-drift")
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
