"""Restarting, recreating, starting and stopping one service, each behind the executor's own protected list and allowlist."""

import os
import sys
from typing import Tuple

from ..failure_hints import failure_reason
from ..service_selection import (
    join_service_list, parse_service_list, PROTECTED_LIFECYCLE_SERVICES, PROTECTED_RESTART_SERVICES,
)
from . import child_process


def _restart_policy(env) -> Tuple[set, list]:
    """(protected, allowed): the services a remote request may never / may touch."""
    protected = PROTECTED_RESTART_SERVICES | set(
        parse_service_list(env.get("COMPOSER_EXCLUDE_SERVICES"))
    )
    allowed = [
        item
        for item in parse_service_list(os.environ.get("COMPOSER_AGENT_RESTART_SERVICES"))
        if item not in protected
    ]
    return protected, allowed


def _run_recreate(operation_id: str, service: str) -> Tuple[int, str]:
    """Recreate one allow-listed service; Compose runs its pre_start hooks."""
    env = child_process._op_env(operation_id)
    protected, allowed = _restart_policy(env)
    if service in protected:
        return 2, f"Service '{service}' is protected from remote recreation."
    if service not in allowed:
        return 2, f"Service '{service}' is not in COMPOSER_AGENT_RESTART_SERVICES."
    from ..launcher import DockerComposeLauncher

    launcher = DockerComposeLauncher()
    launcher.resolve_active_compose_files()
    # A recreated container is built from the interpolated compose config, so it
    # needs the deployment's secrets (a restart reuses the container and never
    # did). Without them web came up on `${DJANGO_SECRET_KEY:-local_secret}` and
    # the compose-default database password and never started (found accepting
    # DjangoLux 1.13.0b5). Refuse rather than recreate on defaults.
    secrets_ok, secrets_error = launcher.resolve_secrets()
    if not secrets_ok:
        return 1, (
            f"{service} was not recreated: the deployment's secrets could not be read, and a "
            f"container built without them would run on compose defaults. {secrets_error}"
        ).strip()[-1000:]
    ready, note = launcher.prepare_app_data([service])
    if not ready:
        return 1, f"{service} was not recreated: {note}".strip()[-1000:]
    ok, out, err = launcher.run_docker_compose(
        ["up", "-d", "--no-deps", "--force-recreate", service], timeout=600,
    )
    return (0, "") if ok else (1, failure_reason(launcher.start_failure(out, err)) or f"Could not recreate {service}.")


def _run_restart(operation_id: str, service: str) -> Tuple[int, str]:
    env = child_process._op_env(operation_id)
    protected, allowed = _restart_policy(env)
    if service in protected:
        return 2, f"Service '{service}' is protected from remote restart."
    if service and service not in allowed:
        return 2, f"Service '{service}' is not in COMPOSER_AGENT_RESTART_SERVICES."
    if not service and not allowed:
        return 2, "Project restart is disabled because no restart allowlist is configured."
    argv = [sys.executable, "-m", "composer", "restart"]
    if service:
        argv.append(service)
    else:
        env["COMPOSER_RESTART_SERVICES"] = join_service_list(allowed)
    return child_process._run(argv, env)


def _run_service_lifecycle(operation_id: str, service: str, action: str) -> Tuple[int, str]:
    """Start/stop an existing auxiliary container without changing its config."""
    env = child_process._op_env(operation_id)
    protected, allowed = _restart_policy(env)
    if service in protected | PROTECTED_LIFECYCLE_SERVICES or service not in allowed:
        return 2, f"Service '{service}' is protected or not in COMPOSER_AGENT_RESTART_SERVICES."
    from ..launcher import DockerComposeLauncher

    launcher = DockerComposeLauncher()
    launcher.resolve_active_compose_files()
    from ..ops import _service_table

    row = next((row for row in _service_table(launcher=launcher) if row["name"] == service), None)
    if row is None or not row[f"can_{action}"]:
        return 2, f"Remote {action} is unavailable for '{service}' in its current state or because it is protected."
    ok, out, err = launcher.run_docker_compose([action, service], timeout=120)
    return (0, "") if ok else (1, failure_reason(launcher.start_failure(out, err)) or f"Could not {action} {service}.")
