"""The Docker work an update needs around the swap: which services restart, how each one is recreated or restarted, the health wait and the backup before it."""

from __future__ import annotations

import os
from pathlib import Path

from ..service_selection import parse_service_list
from .stack_access import _launcher_for

# Services that load DjangoLux from the runtime volume and must pick up a new
# release, restarted where the stack defines them: `worker` from stack schema 5,
# `celery` before it and, for project tasks, alongside it. `dlux-updater` is
# excluded on purpose (see the module docstring).
DEFAULT_RESTART_SERVICES = ("web", "worker", "celery")


def _restart_services(args):
    """``(services, explicit)``: the operator's list, else the defaults."""
    if args.restart_services:
        return list(args.restart_services), True
    configured = parse_service_list(os.environ.get("COMPOSER_DLUX_RESTART_SERVICES", ""))
    if configured:
        return configured, True
    return list(DEFAULT_RESTART_SERVICES), False


def restarts_on_generation(service) -> bool:
    """Does this compose service run DjangoLux's supervisor with its generation watch?"""
    if not isinstance(service, dict):
        return False
    parts = []
    for key in ("entrypoint", "command"):
        value = service.get(key)
        if isinstance(value, str):
            parts.append(value)
        elif isinstance(value, list):
            parts.extend(str(item) for item in value)
    text = " ".join(parts)
    return "dlux.updater.supervisor" in text and "--no-watch" not in text


def _build_operations(args, services, *, only_defined=False):
    """Return `(restart, health_check)` bound to a configured launcher.

    ``only_defined`` drops the services the stack does not define, so the
    defaults fit a stack with `worker`, `celery` or both.
    """
    from ..launcher import DockerComposeLauncher

    launcher = DockerComposeLauncher()
    launcher.compose_file = args.file
    launcher.dev_mode = args.dev
    launcher.resolve_active_compose_files()
    # A recreated container is built from the interpolated compose config, so it
    # needs the deployment's secrets — a restart reuses the existing container
    # and never did. Without them the new container would come up on compose
    # defaults and a placeholder SECRET_KEY; refuse instead (see restart()).
    secrets_ok, secrets_error = launcher.resolve_secrets()
    # They come before the config: `${VAR:?}` makes it unreadable without them.
    config = launcher.compose_config_json() or {}
    defined = config.get("services") if isinstance(config, dict) else None
    if not isinstance(defined, dict):
        defined = {}
    if only_defined and defined:
        services = [name for name in services if name in defined]
    self_restarting = {
        name for name in services if name != "web" and restarts_on_generation(defined.get(name))
    }
    launcher.restart_mode = True
    launcher.restart_service = None
    launcher.restart_services = list(services)

    def restart():
        # The service whose pre_start applies migrations must be RECREATED, not
        # restarted: Compose runs lifecycle hooks on create only, so a restart
        # activates a release whose migrations nobody applies — web and the
        # worker then wait for them for ever and the health gate rolls the
        # update back. Every other service is restarted as before.
        appliers = [name for name in launcher.migration_applier_services() if name in services]
        if appliers and not secrets_ok:
            return False, (
                f"Refusing to recreate {', '.join(appliers)} without the deployment's "
                f"secrets: {secrets_error} The release was not activated."
            )
        ok, out, err = launcher.recreate_containers(appliers)
        if not ok:
            return False, launcher.start_failure(out, err)
        # A task service under the watching supervisor restarts itself when the
        # activation bumps the generation; a second restart from here stopped it
        # again mid-task. web is still restarted: the health gate reads a fresh
        # container.
        rest = [name for name in services if name not in appliers and name not in self_restarting]
        if not rest:
            return True, ""
        launcher.restart_services = list(rest)
        ok, out, err = launcher.restart_containers()
        launcher.restart_services = list(services)
        return ok, "" if ok else launcher.start_failure(out, err)

    def health_check():
        # Scope the health wait to the services actually restarted, so an
        # unrelated unhealthy service does not veto a good update.
        launcher.services = list(services)
        return launcher.monitor_health()

    return restart, health_check


def _project_is_named(launcher) -> bool:
    """Is COMPOSE_PROJECT_NAME set, in the environment or in the ``.env`` Compose reads itself?

    `docker compose restart` then goes by that name when it cannot read the files.
    """
    if os.environ.get("COMPOSE_PROJECT_NAME", "").strip():
        return True
    try:
        return bool(launcher.parse_env_file(Path(".env")).get("COMPOSE_PROJECT_NAME"))
    except (OSError, ValueError):
        return False


def _restart_problem(args, services):
    """``() -> str``: why the restart after the swap could not work, or ''.

    The restart fails for the same reason, but by then the release is active,
    and a release with nothing wrong would be rolled back and quarantined.
    """

    def problem():
        launcher = _launcher_for(args)
        secrets_ok, secrets_error = launcher.resolve_secrets()
        if secrets_ok:
            return ""
        appliers = [name for name in launcher.migration_applier_services() if name in services]
        if appliers:
            return f"{', '.join(appliers)} cannot be recreated without the deployment's secrets: {secrets_error}"
        if launcher.compose_config_json() is None and not _project_is_named(launcher):
            return f"the Compose files cannot be read without the deployment's secrets: {secrets_error}"
        return ""

    return problem


def _pre_update_backup(args):
    """The snapshot to take before the swap, or None.

    None when the operator chose `--backup skip`, and when the executor runs
    this on DjangoLux's behalf (`COMPOSER_OPERATION_ID` is set): DjangoLux took
    the backup itself before handing the update over, and a second one would
    only double the wait.
    """
    if args.backup == "skip" or os.environ.get("COMPOSER_OPERATION_ID"):
        return None
    from ..dlux_snapshot import take_snapshot
    from ..launcher import DockerComposeLauncher

    def snapshot():
        launcher = DockerComposeLauncher()
        launcher.compose_file = args.file
        launcher.dev_mode = args.dev
        launcher.resolve_active_compose_files()
        launcher.resolve_secrets()
        ok, detail = take_snapshot(launcher, args.backup)
        if not ok:
            detail += " Pass --backup skip to update without one."
        return ok, detail

    return snapshot
