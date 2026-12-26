"""The host side of the walk: build the `docker run`, start it for the stack's mounts, read its answer and clear containers a killed deployer left."""

from __future__ import annotations

import json
import os
from datetime import datetime, timezone
from typing import Collection, List, Optional, Tuple

from ..container_names import container_flags
from .access_rule import APP_GID, APP_UID
from .app_mounts import discover_targets, Target
from .data_walk import SIBLING_MANIFEST

SIBLING_ROOT = "/composer-app-data"
MANIFEST_NAME = "app-permissions.tsv.gz"
WALK_TIMEOUT = 6 * 3600
#: Every walk container carries this label (value: the Compose project), so one
#: whose deployer was killed before Docker removed it is cleared on the next run.
WALK_LABEL = "io.dlux.composer.app-permissions"


# ── on the host side (CLI or executor) ──────────────────────────────────────


class PermissionsError(RuntimeError):
    pass


def _volume_exists(runner, name: str) -> bool:
    ok, _out, _err = runner(["docker", "volume", "inspect", name], timeout=20)
    return ok


def sibling_command(
    targets: List[Tuple[Target, bool]],
    *,
    image: str,
    action: str,
    uid: int,
    gid: int,
    depth: Optional[int],
    manifest_dir: Optional[str] = None,
    manifest_name: Optional[str] = None,
    keep_empty: Collection[str] = (),
    owner: str = "",
) -> List[str]:
    """``docker run`` for the walk. ``targets`` pairs each target with whether it may be created.

    ``keep_empty`` holds the labels of the writable named volumes in which a grant
    puts ``KEEP_NAME`` when they are still empty; ``owner`` is the value of ``WALK_LABEL``.
    """
    writes = action in {"apply", "revert"}
    command = [
        "docker", "run", "--rm", "--label", f"{WALK_LABEL}={owner or 'composer'}",
        "--network", "none", "--user", "0:0",
        "--cap-drop", "ALL", "--cap-add", "DAC_READ_SEARCH",
        "--security-opt", "no-new-privileges:true",
    ]
    if writes:
        command += ["--cap-add", "FOWNER", "--cap-add", "CHOWN"]
    specs = []
    for index, (target, create) in enumerate(targets):
        path = f"{SIBLING_ROOT}/{index}"
        if target.kind == "bind" and create:
            # `-v` creates a missing host directory, as `compose up` would; the
            # walk then grants the app group access to it.
            command += ["-v", f"{target.source}:{path}:rw"]
        else:
            mount = f"type={target.kind},source={target.source},target={path}"
            command += ["--mount", mount if writes else mount + ",readonly"]
        entry = {
            "path": path, "label": target.label, "role": target.role, "read_only": target.read_only,
            "kind": target.kind,
        }
        if target.kind == "bind":
            entry["host"] = target.source
        if target.label in keep_empty and action == "apply" and target.kind == "volume" and not target.read_only:
            entry["keep"] = True
        specs.append(entry)
    if manifest_dir:
        command += ["-v", f"{manifest_dir}:{SIBLING_MANIFEST}:rw"]
    spec = {"uid": uid, "gid": gid, "depth": depth, "targets": specs}
    if manifest_name:
        spec["manifest"] = manifest_name
    command += [*container_flags(f"permissions-{action}"), image, "app-permissions", action, "--spec", json.dumps(spec, sort_keys=True)]
    return command


def run(
    launcher,
    action: str,
    *,
    uid: int = APP_UID,
    gid: int = APP_GID,
    depth: Optional[int] = None,
    project_dir: Optional[str] = None,
    revert_manifest: Optional[str] = None,
    keep_empty: bool = False,
    filled_by: Optional[List[str]] = None,
) -> dict:
    """Scan, grant or revert app-data access for this stack; returns the summary.

    ``keep_empty`` (a grant only) adds ``KEEP_NAME`` to each writable named
    volume that is still empty. Pass it only once the app's containers exist,
    so Docker has already filled each volume from the image; ``filled_by`` limits it
    to the volumes those services mount.

    Missing named volumes are left alone here: ``ensure_for_image`` has Compose
    create them before a start, and a ``docker run`` mount would create one
    without Compose's labels or the image's content. A missing bind directory is
    reported by a scan and created by a grant, which then makes it usable to the
    app.
    """
    from ..dlux_runtime_access import self_image

    project = os.path.abspath(project_dir or os.getcwd())
    config = launcher.compose_config_json()
    if not config:
        raise PermissionsError(
            "Could not read the compose configuration."
            + (f"\n{launcher.last_runtime_diagnostic}" if getattr(launcher, "last_runtime_diagnostic", "") else "")
        )
    chosen: List[Tuple[Target, bool]] = []
    missing: List[str] = []
    for target in discover_targets(config, project):
        if target.kind == "volume":
            if not _volume_exists(launcher.run_command, target.source):
                continue
            chosen.append((target, False))
            continue
        visible = project == target.source or target.source.startswith(project + "/")
        if visible and not os.path.exists(target.source):
            if action == "apply":
                chosen.append((target, True))
            else:
                missing.append(target.label)
            continue
        chosen.append((target, False))
    summary = {"action": action, "uid": uid, "gid": gid, "targets": [], "missing": missing, "manifest": ""}
    if not chosen:
        return summary

    manifest_dir = manifest_name = None
    if action == "apply":
        stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
        manifest_dir = os.path.join(project, ".xclude", "composer-check", stamp, "app-permissions")
        manifest_name = MANIFEST_NAME
    elif action == "revert":
        manifest_path = os.path.abspath(str(revert_manifest or ""))
        manifest_dir, manifest_name = os.path.dirname(manifest_path), os.path.basename(manifest_path)

    filled = {target.label for target in discover_targets(config, project, filled_by)} if keep_empty else ()
    owner = str(config.get("name") or project)
    clear_leftover_walks(launcher.run_command, owner)
    command = sibling_command(
        chosen, image=self_image(launcher.run_command), action=action, uid=uid, gid=gid,
        depth=depth, manifest_dir=manifest_dir, manifest_name=manifest_name,
        keep_empty=filled, owner=owner,
    )
    ok, out, err = launcher.run_command(command, timeout=WALK_TIMEOUT)
    lines = [line for line in out.splitlines() if line.strip().startswith("{")]
    if not lines:
        raise PermissionsError(
            "The permissions walk did not report back."
            + (f"\n{(err or out).strip()[-1500:]}" if (err or out).strip() else "")
        )
    summary["targets"] = json.loads(lines[-1]).get("targets", [])
    if action == "apply" and any(item.get("changed") for item in summary["targets"]):
        summary["manifest"] = os.path.join(manifest_dir, manifest_name)
    summary["ok"] = ok
    return summary


def clear_leftover_walks(runner, owner: str) -> List[str]:
    """Remove this project's walk containers that never started or already exited.

    ``docker run --rm`` removes its container when the walk ends; a deployer
    killed between Docker's create and start leaves it ``created``, with no
    Compose label for anything else to find it by. A running walk is left alone.
    """
    removed: List[str] = []
    for status in ("created", "exited", "dead"):
        ok, out, _err = runner(
            ["docker", "ps", "-aq", "--filter", f"label={WALK_LABEL}={owner}", "--filter", f"status={status}"],
            timeout=20,
        )
        if ok and out.split():
            gone, _out, _err = runner(["docker", "rm", "-f", *out.split()], timeout=60)
            if gone:
                removed += out.split()
    return removed
