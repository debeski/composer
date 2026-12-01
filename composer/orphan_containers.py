"""Containers of this Compose project whose service the active Compose files no longer define.

Copying newer release files in first (a pipeline deploy, a hand upgrade) leaves a
retired service's container running: no Compose file names it any more, so the
file-based obsolete-service cleanup never sees it (ledgers E16, E28). Compose
labels every container it creates with its project and service, which is how
they are found here.

``run_compose`` and ``run_command`` have the ``(ok, stdout, stderr)`` shape of
``SubprocessRunnerMixin.run_command``. Anything that cannot be read answers
``None``: nothing is reported and nothing is removed on a guess.
"""

import json
from typing import Any, Callable, Dict, List, Optional, Set, Tuple

from .stack_lifecycle import RESIDENT_SERVICES

PROJECT_LABEL = "com.docker.compose.project"
SERVICE_LABEL = "com.docker.compose.service"
ONEOFF_LABEL = "com.docker.compose.oneoff"

Runner = Callable[..., Tuple[bool, str, str]]

_FORMAT = "\t".join((
    "{{.ID}}",
    '{{.Label "' + SERVICE_LABEL + '"}}',
    '{{.Label "' + ONEOFF_LABEL + '"}}',
    "{{.Names}}",
    "{{.State}}",
))


def defined_services(run_compose: Runner) -> Optional[Tuple[str, Set[str]]]:
    """``(project, services)`` the active Compose files define, or None when unreadable.

    Every profile is enabled so a profiled service's container is never taken for
    an orphan.
    """
    ok, out, _err = run_compose(["--profile", "*", "config", "--format", "json"], timeout=20)
    if not ok:
        return None
    try:
        model = json.loads(out)
    except (TypeError, ValueError):
        return None
    if not isinstance(model, dict) or not isinstance(model.get("services"), dict):
        return None
    project = str(model.get("name") or "").strip()
    services = {str(name) for name in model["services"]}
    if not project or not services:
        return None
    return project, services


def list_orphans(run_command: Runner, project: str, services: Set[str]) -> Optional[List[Dict[str, str]]]:
    """The project's containers whose service is not in ``services``, or None when Docker cannot say.

    One-off ``compose run`` containers and the resident pair are never orphans.
    """
    if not project or not services:
        return None
    ok, out, _err = run_command(
        ["docker", "ps", "-a", "--no-trunc", "--filter", f"label={PROJECT_LABEL}={project}", "--format", _FORMAT],
        timeout=20,
    )
    if not ok:
        return None
    orphans = []
    for line in (out or "").splitlines():
        parts = [part.strip() for part in line.split("\t")]
        if len(parts) < 5:
            continue
        container, service, oneoff, name, state = parts[:5]
        if not container or not service or oneoff.lower() == "true":
            continue
        if service in services or service in RESIDENT_SERVICES:
            continue
        orphans.append({"id": container, "service": service, "name": name.lstrip("/"), "state": state.lower()})
    return orphans


def find(run_compose: Runner, run_command: Runner) -> Optional[Dict[str, Any]]:
    """``{"project", "orphans"}``, or None when the Compose files or Docker cannot be read."""
    definition = defined_services(run_compose)
    if definition is None:
        return None
    project, services = definition
    orphans = list_orphans(run_command, project, services)
    if orphans is None:
        return None
    return {"project": project, "orphans": orphans}


def describe(orphans: List[Dict[str, str]]) -> str:
    """``name (service, state)`` for each, joined."""
    return ", ".join(
        f"{entry.get('name') or entry['id'][:12]} ({entry['service']}, {entry.get('state') or 'unknown'})"
        for entry in orphans
    )


def remove(run_command: Runner, orphans: List[Dict[str, str]]) -> Tuple[List[str], List[str]]:
    """Stop each, turn its restart policy off, then remove it; volumes are kept (no ``-v``).

    Returns ``(removed names, failures)``. A container that does not stop is not removed.
    """
    removed: List[str] = []
    failed: List[str] = []
    for entry in orphans:
        container = entry["id"]
        label = entry.get("name") or container[:12]
        stopped, out, err = run_command(["docker", "stop", container], timeout=120)
        if not stopped:
            failed.append(f"{label} (stop: {(err or out or 'docker stop failed').strip()[:200]})")
            continue
        run_command(["docker", "update", "--restart=no", container], timeout=30)
        deleted, out, err = run_command(["docker", "rm", container], timeout=60)
        if deleted:
            removed.append(label)
        else:
            failed.append(f"{label} (rm: {(err or out or 'docker rm failed').strip()[:200]})")
    return removed, failed
