"""What the containers are doing: the state of each service, container restarts, and the state and last log lines of the ones that failed."""

from typing import Dict, List, Optional, Tuple

from ..constants import SERVICE_FAILED, SERVICE_HEALTHY, SERVICE_NOT_SEEN, SERVICE_STARTING, SERVICE_UPDATING
from ..failure_hints import likely_cause, next_steps, uninformative
from ..service_selection import scoped_service_list


# A service is as well as its worst container: with replicas, `ps` lists several.
_WORST_FIRST = (SERVICE_FAILED, SERVICE_NOT_SEEN, SERVICE_STARTING, SERVICE_HEALTHY)


def _container_state(state: str, health: str, exit_code: str) -> str:
    if state == "running":
        if not health or health == "healthy":
            return SERVICE_HEALTHY
        return SERVICE_STARTING if health == "starting" else SERVICE_FAILED
    if state in {"created", "restarting", "starting"}:
        return SERVICE_STARTING
    if state in {"exited", "dead"} or (exit_code and exit_code != "0"):
        return SERVICE_FAILED
    return SERVICE_NOT_SEEN


class ServiceStateMixin:
    """Reads service state and explains a failed one."""

    def get_compose_ps_entries(self, include_all: bool = False) -> Tuple[bool, List[Dict[str, str]], str]:
        args = ["ps"]
        if include_all:
            args.append("--all")
        args.extend(["--format", "json"])

        ok, out, err = self.run_docker_compose(args, timeout=10)
        if not ok:
            return False, [], self.build_failure_detail(out, err)
        return True, self.parse_compose_json_output(out), ""

    def collect_service_diagnostics(
        self, include_logs: bool = True, log_services: Optional[List[str]] = None,
        culprits: Optional[List[str]] = None,
    ) -> str:
        """Failing services' state, and the last log lines of those and ``log_services``.

        ``culprits`` (a service whose start hook failed) come first, then
        services that crash (restarting, or exited non-zero), then the merely
        unhealthy: a `web` waiting for the migrations a crashing `worker` never
        applies is downstream, and the next steps name the service that failed
        (R2-002). Logs are quoted without traceback caret lines.
        """
        ok, services, detail = self.get_compose_ps_entries(include_all=True)
        if not ok:
            return detail

        excluded = set(getattr(self, "exclude_services", []) or [])
        issues: List[str] = []
        failed_services: List[str] = []
        crashing: List[str] = []
        exit_codes: Dict[str, str] = {}

        for service in services:
            name = service.get("Service") or service.get("Name") or "unknown"
            if name in excluded:
                continue
            state = str(service.get("State", "")).lower()
            health = str(service.get("Health", "")).lower()
            exit_code = str(service.get("ExitCode", "")).strip()
            exit_codes[name] = exit_code

            if state in {"exited", "dead"} or health == "unhealthy":
                message = f"{name}: state={state or 'unknown'}"
                if health:
                    message += f", health={health}"
                if exit_code and exit_code != "0":
                    message += f", exit_code={exit_code}"
                issues.append(message)
                failed_services.append(name)
                if state in {"exited", "dead"} and exit_code not in {"", "0"}:
                    crashing.append(name)
            elif state == "restarting":
                issues.append(f"{name}: state=restarting")
                failed_services.append(name)
                crashing.append(name)

        sections: List[str] = []
        if issues:
            sections.append("Service state:\n" + "\n".join(f"- {issue}" for issue in issues))

        if include_logs:
            # A service that crashed long ago and is not asked about never hides the one that is.
            asked = [name for name in crashing if not log_services or name in log_services]
            first = [name for name in list(culprits or []) + asked if name not in excluded]
            wanted = list(dict.fromkeys(first + list(log_services or []) + crashing))
            wanted += [name for name in failed_services if name not in wanted]
            for service_name in wanted[:3]:
                ok, out, err = self.run_docker_compose(
                    ["logs", "--no-color", "--tail", "25", service_name],
                    timeout=15,
                )
                summary = "\n".join(
                    line for line in self.summarize_output(out, err, max_lines=12).splitlines()
                    if not uninformative(line)
                )
                if summary:
                    sections.append(f"{service_name} logs:\n{summary}")
                cause = likely_cause(service_name, f"{out}\n{err}", exit_codes.get(service_name))
                if cause:
                    sections.append(f"{service_name}: {cause}")
            sections.append(next_steps(list(dict.fromkeys(first)) or wanted[:3]))

        return "\n\n".join(section for section in sections if section.strip())

    def mark_services_updating(self, scope=None):
        """Flag the services an operation is about to replace.

        Their last known health was measured on the container being replaced, so
        leaving them green through the pull and recreate reports a state that is
        no longer being observed. Health monitoring resolves each one back.
        """
        targets = scoped_service_list(scope) or self.services
        excluded = set(getattr(self, "exclude_services", []) or [])
        for service in targets:
            if service not in excluded:
                self.service_state[service] = SERVICE_UPDATING

    def update_service_states(self) -> bool:
        ok, services, detail = self.get_compose_ps_entries()
        if not ok:
            self.last_runtime_diagnostic = detail
            return False

        seen = set()
        states: Dict[str, str] = {}
        excluded = set(getattr(self, "exclude_services", []) or [])
        self.service_container_ids = {}
        self.restarting_services = []
        for svc in services:
            try:
                name = svc["Service"]
                if name in excluded:
                    continue
                state = str(svc.get("State", "")).lower()
                health = str(svc.get("Health", "")).lower()
                exit_code = str(svc.get("ExitCode", "")).strip()

                seen.add(name)
                container_id = str(svc.get("ID") or "").strip()
                if container_id:
                    self.service_container_ids.setdefault(name, []).append(container_id)
                if state == "restarting" and name in self.services:
                    self.restarting_services.append(name)

                found = _container_state(state, health, exit_code)
                states[name] = min(states.get(name, found), found, key=_WORST_FIRST.index)
            except Exception:
                continue

        self.service_state.update(states)
        for s in self.services:
            if s not in seen:
                self.service_state[s] = SERVICE_NOT_SEEN
        self.last_runtime_diagnostic = ""
        return True

    def container_restart_markers(self) -> Dict[str, Dict[str, Tuple[int, str]]]:
        """``{service: {container_id: (RestartCount, StartedAt)}}`` for the last poll.

        Best effort: an inspect that fails yields what it could read, so a
        container removed between the two calls is simply absent.
        """
        ids = {
            container_id: service
            for service, containers in (getattr(self, "service_container_ids", {}) or {}).items()
            if service in self.services
            for container_id in containers
        }
        if not ids:
            return {}
        _, out, _ = self.run_command(
            ["docker", "inspect", "--format", "{{.Id}} {{.RestartCount}} {{.State.StartedAt}}", *ids],
            timeout=10,
        )
        markers: Dict[str, Dict[str, Tuple[int, str]]] = {}
        for line in (out or "").splitlines():
            parts = line.split()
            if len(parts) < 2:
                continue
            full_id = parts[0]
            service = next(
                (svc for cid, svc in ids.items() if full_id.startswith(cid) or cid.startswith(full_id)),
                None,
            )
            if service is None:
                continue
            try:
                count = int(parts[1])
            except ValueError:
                continue
            started_at = parts[2] if len(parts) > 2 else ""
            markers.setdefault(service, {})[full_id] = (count, started_at)
        return markers
