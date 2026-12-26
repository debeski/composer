"""The services table and the control of one allow-listed service, read from Docker or through the executor."""

from __future__ import annotations

import json
import os
from typing import Optional

from ..agent_protocol import redact_text
from .documents import MAX_MESSAGE_CHARS


def _stack_launcher(runtime):
    from ..launcher import DockerComposeLauncher

    launcher = DockerComposeLauncher()
    launcher.compose_file = getattr(runtime.args, "file", None)
    launcher.dev_mode = getattr(runtime.args, "dev", False)
    launcher.resolve_active_compose_files()
    return launcher


def _row_rank(row: dict) -> tuple:
    """Of a service's containers the table shows the worst one that runs; a stopped one only when none does."""
    states, healths = ("restarting", "running", "paused"), ("unhealthy", "starting")
    return (states.index(row["state"]) if row["state"] in states else len(states),
            healths.index(row["health"]) if row["health"] in healths else len(healths))


def _parse_ps(text: str) -> dict:
    """`docker compose ps --format json`: one object per line, or one array."""
    rows = []
    text = (text or "").strip()
    if text.startswith("["):
        try:
            rows = json.loads(text)
        except ValueError:
            rows = []
    else:
        for line in text.splitlines():
            try:
                rows.append(json.loads(line))
            except ValueError:
                continue
    states = {}
    for row in rows if isinstance(rows, list) else []:
        if isinstance(row, dict) and row.get("Service"):
            found = {
                "state": str(row.get("State") or ""),
                "health": str(row.get("Health") or ""),
                "status": str(row.get("Status") or "")[:120],
            }
            states[row["Service"]] = min(states.get(row["Service"], found), found, key=_row_rank)
    return states


def _service_states(launcher) -> list:
    """Each Compose service with its state, health, status and restart label.

    The Docker half of the services table, run where the Docker socket is: in
    the executor of an executor deployment. Only these fields leave it.
    """
    ok, out, err = launcher.run_docker_compose(["config", "--format", "json"], timeout=60)
    if not ok:
        raise ValueError(redact_text(err or out or "docker compose config failed.")[:MAX_MESSAGE_CHARS])
    try:
        services = json.loads(out).get("services") or {}
    except (ValueError, AttributeError):
        raise ValueError("docker compose config returned invalid JSON.")
    _ok, ps_out, _err = launcher.run_docker_compose(["ps", "--all", "--format", "json"], timeout=60)
    states = _parse_ps(ps_out)
    rows = []
    for name in sorted(services):
        labels = (services[name] or {}).get("labels") or {}
        label = str(labels.get("org.dlux.restart") or "") if isinstance(labels, dict) else ""
        state = states.get(name, {"state": "absent", "health": "", "status": ""})
        rows.append({"name": name, **state, "restart_label": label})
    return rows


def _compose_target(runtime) -> dict:
    """Which Compose files of the project a read is about (the executor's payload)."""
    return {
        "dev": bool(getattr(runtime.args, "dev", False)),
        "file": getattr(runtime.args, "file", None) or "",
    }


def _clean_state_row(row) -> Optional[dict]:
    if not isinstance(row, dict) or not isinstance(row.get("name"), str) or not row["name"]:
        return None
    return {
        "name": row["name"][:200],
        "state": str(row.get("state") or "")[:32],
        "health": str(row.get("health") or "")[:32],
        "status": str(row.get("status") or "")[:120],
        "restart_label": str(row.get("restart_label") or "")[:32],
    }


def _executor_service_states(runtime) -> list:
    from .. import executor_client

    result = executor_client.read("services_state", _compose_target(runtime))
    rows = result.get("services")
    if not isinstance(rows, list):
        raise ValueError("composer-executor returned no services table.")
    return [row for row in (_clean_state_row(item) for item in rows) if row]


def _service_table(runtime=None, *, launcher=None) -> list:
    """Every Compose service, its state, and whether a request may restart it."""
    from .. import executor_client
    from ..executor_ops import _restart_policy
    from ..service_selection import PROTECTED_LIFECYCLE_SERVICES

    if launcher is None and executor_client.reads_via_executor():
        states = _executor_service_states(runtime)
    else:
        states = _service_states(launcher or _stack_launcher(runtime))
    protected, allowed = _restart_policy(os.environ)
    table = []
    for row in states:
        name, label = row["name"], row["restart_label"]
        can_restart = name in allowed and name not in protected and label != "protected"
        can_lifecycle = can_restart and name not in PROTECTED_LIFECYCLE_SERVICES
        table.append({
            **row,
            "can_restart": can_restart,
            "can_lifecycle": can_lifecycle,
            "can_start": can_lifecycle and row["state"] in ("created", "exited", "stopped"),
            "can_stop": can_lifecycle and row["state"] in ("running", "restarting", "paused"),
        })
    return table


def _list_services(runtime) -> dict:
    return {"exit_code": 0, "services": _service_table(runtime), "findings": []}


def _requested_service(runtime, request, *, restartable: bool, action="") -> str:
    service = str(request.get("service") or "").strip()
    table = {row["name"]: row for row in _service_table(runtime)}
    if service not in table:
        raise ValueError(f"'{service}' is not a service of this deployment.")
    if restartable and not table[service]["can_restart"]:
        raise ValueError(
            f"'{service}' may not be restarted remotely (protected, or not in COMPOSER_AGENT_RESTART_SERVICES)."
        )
    if action in ("start", "stop") and not table[service][f"can_{action}"]:
        raise ValueError(f"Remote {action} is unavailable for '{service}' (protected or incompatible current state).")
    return service


def _restart_service(runtime, request, *, op: str) -> dict:
    """Control one allow-listed service through the executor."""
    import uuid

    from .. import executor_client

    service = _requested_service(runtime, request, restartable=True, action=op)
    if not executor_client.executor_configured():
        raise ValueError("Controlling a service needs composer-executor, which this deployment does not define.")
    exit_code, detail = executor_client.run_operation(op, {"service": service}, operation_id=str(uuid.uuid4()))
    verb = {"start": "Started", "stop": "Stopped", "recreate": "Recreated", "restart": "Restarted"}[op]
    if exit_code != 0:
        raise ValueError(redact_text(detail or f"Could not {op} {service} (exit {exit_code}).")[:MAX_MESSAGE_CHARS])
    return {
        "exit_code": 0,
        "service": service,
        "findings": [{"name": f"service-{op}", "level": "ok", "message": f"{verb} {service}."}],
    }
