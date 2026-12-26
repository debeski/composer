"""The services check: which services crash-loop, are unhealthy, or do not run while the rest of the stack does."""

from typing import Any, Dict, List, Optional, Tuple

from .findings import _result, FAIL, OK, WARN


class RunningServicesMixin:
    def _check_service_states(self) -> Optional[Dict[str, Any]]:
        """Are any of the stack's containers crash-looping, restarting or unhealthy?"""
        containers = self._container_states()
        if not containers:
            return None
        looping = sorted({entry["service"] for entry in containers if self._crash_looping(entry)})
        unhealthy = sorted({
            entry["service"] for entry in containers
            if entry["health"] == "unhealthy" and entry["service"] not in looping
        })
        stopped, residents = self._stopped_services(containers, looping)
        if not looping and not unhealthy and not stopped and not residents:
            running = sum(1 for entry in containers if entry["state"] == "running")
            return _result(OK, "services", f"No service is crash-looping or unhealthy ({running} running).")
        parts = []
        for service in looping:
            restarts = max(entry["restarts"] for entry in containers if entry["service"] == service)
            error = self._last_error_line(service)
            parts.append(
                f"{service} keeps restarting ({restarts} restart(s))"
                + (f"; last error: {error}" if error else "")
            )
        parts += [f"{service} is unhealthy" for service in unhealthy]
        parts += stopped + residents
        celery = self._celery_unusable() if "celery" in looping else ""
        if celery:
            fix = f"{celery} Run './start.sh check --fix' to remove celery (worker runs DjangoLux's tasks)."
        elif looping or unhealthy or stopped:
            fix = "Read the service's log ('./start.sh logs <service>'), fix the cause, then redeploy."
        else:
            fix = "Run './start.sh' to start them again."
        return _result(FAIL if looping or stopped else WARN, "services", "; ".join(parts) + ".", fix=fix)

    #: App services the site and DjangoLux's tasks need while the stack runs.
    _REQUIRED_RUNNING = {
        "web": "the site does not answer",
        "worker": "DjangoLux's queued tasks and schedules (backups) never run",
    }
    _RESIDENT_ROLES = {
        "composer-executor": "updates, rollbacks and the Operations panel's apply cannot run",
        "composer-agent": "no update checks, maintenance page or Operations panel",
    }

    def _stopped_services(self, containers: List[Dict[str, Any]], looping) -> Tuple[List[str], List[str]]:
        """``(app, resident)`` findings for services that do not run while the rest of the stack does."""
        if not any(entry["state"] == "running" for entry in containers):
            return [], []
        by_service: Dict[str, List[Dict[str, Any]]] = {}
        for entry in containers:
            by_service.setdefault(entry["service"], []).append(entry)

        def describe(service: str, short: bool = False) -> str:
            rows = by_service.get(service) or []
            if not rows:
                return "no container" if short else "has no container"
            if all(row["state"] == "created" for row in rows):
                return "created, never started" if short else "never started"
            code = next((row.get("exit_code") for row in rows if row.get("exit_code") not in (None, "")), None)
            if short:
                return "stopped" + (f", exit {code}" if code is not None else "")
            return "has stopped" + (f" (exit {code})" if code is not None else "")

        def down(service: str) -> bool:
            rows = by_service.get(service) or []
            return service not in looping and not any(row["state"] in ("running", "restarting") for row in rows)

        services = set(self.services)
        app = [
            f"{service} {describe(service)}, so {why}"
            for service, why in self._REQUIRED_RUNNING.items() if service in services and down(service)
        ]
        resident = [
            f"{service} is not running ({describe(service, short=True)}): {why}"
            for service, why in self._RESIDENT_ROLES.items() if service in services and down(service)
        ]
        return app, resident
