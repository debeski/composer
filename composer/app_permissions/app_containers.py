"""The app's image, containers and volumes as Docker has them: read or fetch the image `up` will run, create what is missing, restart what stopped on the refusal."""

from __future__ import annotations

import os
from typing import List, Optional, Tuple

from .access_rule import GATE_EXIT, parse_user
from .app_mounts import app_services, discover_targets
from .sibling_run import _volume_exists, PermissionsError


def image_identity(runner, image: str) -> Tuple[str, Optional[int], Optional[int]]:
    """``parse_user`` of the local image, or ``("unknown", None, None)`` when it is not here."""
    ok, out, _err = runner(["docker", "image", "inspect", image, "--format", "{{.Config.User}}"], timeout=20)
    if not ok:
        return "unknown", None, None
    return parse_user(out.strip())


def _project_containers(runner, project: str) -> List[Tuple[str, str]]:
    """``[(id, service)]`` of the project's service containers (one-off ``run`` containers excluded)."""
    ok, out, _err = runner(
        ["docker", "ps", "-a", "--no-trunc", "--filter", f"label=com.docker.compose.project={project}",
         "--filter", "label=com.docker.compose.oneoff=False",
         "--format", '{{.ID}} {{.Label "com.docker.compose.service"}} {{.Names}}'],
        timeout=20,
    )
    if not ok:
        raise PermissionsError("docker ps failed")
    rows = []
    for line in out.splitlines():
        parts = line.split()
        # Compose names init containers <project>-<service>-pre_start-<n>.
        if len(parts) == 3 and "-pre_start-" not in parts[2] and "-post_start-" not in parts[2]:
            rows.append((parts[0], parts[1]))
    return rows


def converge_app_containers(launcher, config: dict, only: Optional[List[str]] = None) -> Tuple[bool, str]:
    """Create or recreate, without starting, the app containers ``up`` would create or recreate.

    No ``--no-recreate`` and no ``--force-recreate``: Compose decides as ``up``
    does (a changed definition or image), so a container that is current, and
    running, is left as it is. ``only`` names the services that ``up`` reaches: one
    recreated here outside them would stay stopped. ``(ok, detail)``.
    """
    services = [name for name in app_services(config) if only is None or name in only]
    if not services:
        return True, ""
    ok, out, err = launcher.run_docker_compose(
        ["up", "--no-start", "--no-deps", *services], timeout=CREATE_TIMEOUT,
    )
    return ok, "" if ok else (err or out or "").strip()[-1500:]


def missing_app_containers(launcher, config: dict) -> List[str]:
    """The app services that have no container yet (all of them when Docker cannot say)."""
    services = app_services(config)
    project = str(config.get("name") or "")
    if not services:
        return []
    if not project:
        return services
    try:
        present = {service for _id, service in _project_containers(launcher.run_command, project)}
    except PermissionsError:
        return services
    return [service for service in services if service not in present]


def restart_refused(launcher, config: dict, *, exited: bool = False) -> List[str]:
    """Restart the app containers a refused start left looping, after a grant.

    A container in Docker's restart backoff keeps its definition, so ``up``
    leaves it alone and the health check reads the old loop. ``docker restart``
    starts it again at once on the data the grant fixed; restarting creates no
    container, so Docker does not refill a volume. ``exited`` also starts the
    app containers that stopped on the gate's exit 78 (for ``check --fix``,
    where no ``up`` follows). Returns the services restarted.
    """
    services = set(app_services(config))
    project = str(config.get("name") or "")
    if not services or not project:
        return []
    try:
        rows = [(cid, service) for cid, service in _project_containers(launcher.run_command, project)
                if service in services]
    except PermissionsError:
        return []
    if not rows:
        return []
    ok, out, _err = launcher.run_command(
        ["docker", "inspect", "--format", "{{.Id}} {{.State.Status}} {{.State.Restarting}} {{.State.ExitCode}}",
         *[cid for cid, _service in rows]],
        timeout=20,
    )
    if not ok:
        return []
    states = {}
    for line in out.splitlines():
        parts = line.split()
        if len(parts) == 4:
            states[parts[0]] = parts[1:]
    chosen = []
    for cid, service in rows:
        status, restarting, code = states.get(cid, ("", "", ""))
        if restarting == "true" or status == "restarting" or (exited and status == "exited" and code == str(GATE_EXIT)):
            chosen.append((cid, service))
    if not chosen:
        return []
    ok, _out, _err = launcher.run_command(["docker", "restart", *[cid for cid, _service in chosen]], timeout=180)
    return sorted({service for _cid, service in chosen}) if ok else []


def _compose(launcher, args: List[str]) -> Tuple[bool, str, str]:
    """A compose pull or build through the launcher, with the same env (and progress) ``up`` gets."""
    stream = getattr(launcher, "run_docker_compose_streaming", None)
    emit = getattr(launcher, "emit_pull_progress", None)
    if stream is None or emit is None:
        return launcher.run_docker_compose(args)
    progress = getattr(launcher, "pull_progress", None)
    if progress is not None:
        progress.reset()
    label = "Pull" if args[0] == "pull" else "Build"
    return stream(args, progress_callback=lambda line: emit(label, line))


def fetch_app_image(launcher, config: dict, image: str) -> Tuple[str, Optional[int], Optional[int], str]:
    """``image_identity`` of the image ``up`` is about to run, fetching it first when needed.

    ``up`` pulls an image that is not on the host and builds one with ``--build``,
    then recreates at once, so reading only what is local would grant for the
    wrong user, or for none. The app services are pulled (or built, for those
    with a ``build`` section) here instead, the way ``up`` would get them. The
    last item is the pull or build output when the image still cannot be read.
    """
    services = app_services(config)
    specs = config.get("services") or {}
    buildable = [name for name in services if isinstance(specs.get(name), dict) and specs[name].get("build")]
    if buildable and getattr(launcher, "build_images", False):
        ok, out, err = _compose(launcher, ["build", *buildable])
        if not ok:
            return "unknown", None, None, (err or out).strip()
    kind, uid, gid = image_identity(launcher.run_command, image)
    if kind != "unknown" or not services:
        return kind, uid, gid, ""
    pull = ["pull", "--ignore-pull-failures"] if buildable else ["pull"]
    ok, out, err = _compose(launcher, [*pull, *services])
    detail = (err or out).strip()
    kind, uid, gid = image_identity(launcher.run_command, image)
    if kind == "unknown" and buildable:
        ok, out, err = _compose(launcher, ["build", *buildable])
        detail = (err or out).strip()
        kind, uid, gid = image_identity(launcher.run_command, image)
    return kind, uid, gid, detail if kind == "unknown" else ""


#: Seconds Compose may take to create the app services' containers and volumes.
CREATE_TIMEOUT = 900


def missing_app_volumes(launcher, config: dict, project_dir: Optional[str] = None) -> List[str]:
    """The named volumes an app service mounts that Docker has not created yet."""
    project = os.path.abspath(project_dir or os.getcwd())
    return [
        target.label for target in discover_targets(config, project)
        if target.kind == "volume" and not _volume_exists(launcher.run_command, target.source)
    ]


def create_app_volumes(launcher, config: dict) -> Tuple[bool, str]:
    """Have Compose create the app services' missing containers, and with them their missing volumes.

    Docker fills a new named volume from the image's mount point when the first
    container that mounts it is created, and gives the volume's root that mount
    point's owner and mode. A plain ``USER 10001:0`` image has root 0755 mount
    points, so a volume first created by ``up`` refuses the app at its first
    start. Creating the app services' containers first (``up --no-start
    --no-deps --no-recreate``: nothing starts, no other service is created, and a
    container that exists is left as it is, so a running stack keeps serving if
    the grant then fails) lets Docker do that fill, with Compose's own labels on
    the volumes, before the grant; ``up`` then starts these same containers.
    ``(ok, detail)``.
    """
    services = app_services(config)
    if not services:
        return True, ""
    ok, out, err = launcher.run_docker_compose(
        ["up", "--no-start", "--no-deps", "--no-recreate", *services], timeout=CREATE_TIMEOUT,
    )
    return ok, "" if ok else (err or out or "").strip()[-1500:]
