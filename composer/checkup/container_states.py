"""What Docker says of the stack's containers: state, health, restarts, whether one is crash-looping, and the last error line of its log."""

import json
import re
from typing import Any, Dict, List


class ContainerStatesMixin:
    # A container restarted this often, and started this recently, is crash-looping
    # even when `ps` catches it between two restarts.
    CRASH_LOOP_RESTARTS = 3
    CRASH_LOOP_WINDOW_SECONDS = 120

    def _container_states(self) -> List[Dict[str, Any]]:
        """``[{service, name, state, health, restarts, started_at}]`` for the stack's containers.

        Empty when Docker cannot say: the check then reports nothing rather than guessing.
        """
        ok, out, _err = self.run_docker_compose(["ps", "--all", "--format", "json"], timeout=20)
        if not ok or not out.strip():
            return []
        try:
            parsed = json.loads(out)
            rows = parsed if isinstance(parsed, list) else [parsed]
        except ValueError:
            rows = []
            for line in out.splitlines():
                try:
                    rows.append(json.loads(line))
                except ValueError:
                    continue
        containers = [
            {
                "service": str(row.get("Service") or ""),
                "name": str(row.get("Name") or row.get("ID") or ""),
                "id": str(row.get("ID") or ""),
                "state": str(row.get("State") or "").lower(),
                "health": str(row.get("Health") or "").lower(),
                "exit_code": row.get("ExitCode"),
                "restarts": 0,
                "started_at": "",
            }
            for row in rows if isinstance(row, dict) and row.get("Service")
        ]
        ids = [entry["id"] or entry["name"] for entry in containers]
        if ids:
            ok, out, _err = self.run_command(
                ["docker", "inspect", "--format",
                 "{{.Id}}|{{.Name}}|{{.RestartCount}}|{{.State.Restarting}}|{{.State.StartedAt}}", *ids],
                timeout=20,
            )
            details = {}
            for line in (out.splitlines() if ok else []):
                parts = line.split("|")
                if len(parts) == 5:
                    details[parts[0]] = parts
                    details[parts[1].lstrip("/")] = parts
            for entry in containers:
                found = next(
                    (details[key] for key in details if entry["id"] and key.startswith(entry["id"])),
                    details.get(entry["name"]),
                )
                if not found:
                    continue
                try:
                    entry["restarts"] = int(found[2])
                except ValueError:
                    pass
                if found[3] == "true":
                    entry["state"] = "restarting"
                entry["started_at"] = found[4]
        return containers

    @classmethod
    def _crash_looping(cls, entry: Dict[str, Any], now=None) -> bool:
        if entry["state"] == "restarting":
            return True
        if entry["restarts"] < cls.CRASH_LOOP_RESTARTS or entry["state"] != "running":
            return False
        from datetime import datetime, timezone

        try:
            started = datetime.fromisoformat(entry["started_at"].replace("Z", "+00:00")[:32])
        except ValueError:
            return False
        if started.tzinfo is None:
            started = started.replace(tzinfo=timezone.utc)
        now = now or datetime.now(timezone.utc)
        return (now - started).total_seconds() < cls.CRASH_LOOP_WINDOW_SECONDS

    _ADDRESS = re.compile(r"(?<![\w.])(?:\d{1,3}\.){3}\d{1,3}(?::\d+)?(?![\w.])")

    def _last_error_line(self, service: str) -> str:
        """The last error line of the service's log, container addresses replaced by "<address>"."""
        ok, out, err = self.run_docker_compose(["logs", "--no-color", "--tail", "30", service], timeout=20)
        lines = [
            self._ADDRESS.sub("<address>", line.split("|", 1)[-1].strip())
            for line in (out or err or "").splitlines() if line.strip()
        ]
        for line in reversed(lines):
            if "error" in line.lower() or "exception" in line.lower():
                return line[:200]
        return lines[-1][:200] if lines else ""
