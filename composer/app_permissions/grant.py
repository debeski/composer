"""The whole grant before `up` (`ensure_for_image`) and the `composer app-permissions` command."""

from __future__ import annotations

import argparse
import os
import sys
from typing import List, Optional, Tuple

from .app_containers import (
    converge_app_containers, create_app_volumes, fetch_app_image, missing_app_containers, missing_app_volumes,
    restart_refused,
)
from .app_mounts import discover_targets
from .data_walk import KEEP_NAME, run_sibling
from .sibling_run import PermissionsError, run
from .walk_report import refusal, totals


def ensure_for_image(
    launcher, image: str, config: Optional[dict] = None, *, services: Optional[List[str]] = None,
) -> Tuple[bool, str]:
    """Before ``up``: grant the image's non-root uid what it needs, or refuse.

    A root image needs nothing. An image that is not on the host yet is pulled
    (or built) first, so the uid is read from the image ``up`` will run; when it
    still cannot be read, nothing is recreated.

    Docker refills an empty named volume from the image, and resets its root to
    the image's mount point, each time it creates a container that mounts it.
    So the app's containers are created first whenever one of them, or one of
    its volumes, does not exist yet (``create_app_volumes``). When a writable
    volume is still empty after the grant, the containers ``up`` would recreate
    (a changed definition or image) are recreated now, unstarted
    (``converge_app_containers``), so Docker fills or resets the volume before
    the grant runs again; that grant writes ``KEEP_NAME`` into each volume still
    empty, so no later create (a force-recreate, ``compose run``) undoes it, and
    no image content is held out of a volume Docker had not filled yet. ``up``
    then only starts them. App containers already looping on the refusal are
    restarted.

    ``services`` are the ones that ``up`` reaches (None: all). No app container
    outside them is recreated, and an empty volume only those mount is left for
    the run that reaches them: Docker may not have filled it yet.
    """
    if config is None:
        config = launcher.compose_config_json() or {}
    kind, uid, gid, detail = fetch_app_image(launcher, config, image)
    if kind == "unknown":
        return False, (
            f"Could not read which user {image} runs as: it is not on this host and could not be "
            "pulled or built, so nothing was recreated."
            + (f"\n{detail[-1500:]}" if detail else "")
        )
    if kind == "root":
        return True, ""
    if kind == "named":
        return False, (
            f"{image} runs as a named user, so Composer cannot tell which uid needs access to "
            "the app's data. Use a numeric USER uid:gid in the Dockerfile (DjangoLux images use 10001:0)."
        )
    missing = missing_app_volumes(launcher, config)
    absent = missing_app_containers(launcher, config)
    if missing or absent:
        created, detail = create_app_volumes(launcher, config)
        if not created:
            what = ", ".join(missing) if missing else "the containers of " + ", ".join(absent)
            return False, (
                f"Could not create {what} for uid {uid} (gid {gid}) to be granted access "
                "before the first start, so nothing was started."
                + (f"\n{detail}" if detail else "")
            )
    try:
        scan = run(launcher, "scan", uid=uid, gid=gid)
        reached = {target.label for target in discover_targets(config, os.getcwd(), services)}
        empty = any(item.get("empty") and item["label"] in reached for item in scan["targets"])
        if not totals(scan)["wrong"] and not scan["missing"] and not empty:
            return True, ""
        summary = run(launcher, "apply", uid=uid, gid=gid) if totals(scan)["wrong"] or scan["missing"] else None
    except PermissionsError as exc:
        return False, f"Could not prepare the app's data for uid {uid} (gid {gid}): {exc}"
    if summary is not None and (totals(summary)["errors"] or not summary.get("ok", True)):
        return False, refusal(summary, uid, gid, "run ./start.sh again", outcome=", so nothing was recreated")
    changed = totals(summary)["changed"] if summary is not None else 0
    manifests = [summary["manifest"]] if summary is not None and summary.get("manifest") else []
    if empty:
        converged, detail = converge_app_containers(launcher, config, services)
        if not converged:
            return False, (
                f"Could not create the app's containers for uid {uid} (gid {gid}) before the grant, so nothing "
                "was started." + (f"\n{detail}" if detail else "")
            )
        try:
            summary = run(launcher, "apply", uid=uid, gid=gid, keep_empty=True, filled_by=services)
        except PermissionsError as exc:
            return False, f"Could not prepare the app's data for uid {uid} (gid {gid}): {exc}"
        if totals(summary)["errors"] or not summary.get("ok", True):
            return False, refusal(
                summary, uid, gid, "run ./start.sh again",
                outcome=" (its containers were created but not started)",
            )
        changed += totals(summary)["changed"]
        if summary.get("manifest"):
            manifests.append(summary["manifest"])
    counts = dict(totals(summary), changed=changed)
    summary = dict(summary, manifest=", ".join(manifests))
    restarted = restart_refused(launcher, config) if counts["changed"] else []
    if not counts["changed"] and not counts["kept"] and not counts["hardlinks"]:
        return True, ""
    note = f"App data ready for uid {uid} (gid {gid})"
    if counts["changed"]:
        note += f": granted group access to {counts['changed']} entries (manifest {summary['manifest']})"
    if counts["kept"]:
        note += (
            f"; added {KEEP_NAME} to {counts['kept']} empty volume(s), so Docker does not reset their root "
            "when it creates a container"
        )
    if counts["hardlinks"]:
        note += f"; {counts['hardlinks']} multiply-linked file(s) left unchanged"
    if restarted:
        note += f"; restarted {', '.join(restarted)}, which had stopped on the refusal"
    return True, note + "."


def run_cli(argv: List[str]) -> int:
    """``composer app-permissions revert <manifest>``, and the sibling actions."""
    if "--spec" in argv:
        return run_sibling(argv)
    parser = argparse.ArgumentParser(
        prog="composer app-permissions",
        description="Undo a group-access grant from its manifest. To grant access, run 'composer check --fix'.",
    )
    parser.add_argument("action", choices=["revert"])
    parser.add_argument("manifest", help="app-permissions.tsv.gz written by a grant")
    parser.add_argument("-f", "--file", help="Compose file")
    parser.add_argument("-d", "--dev", action="store_true", help="Development compose files")
    args = parser.parse_args(argv)

    from ..launcher import DockerComposeLauncher

    launcher = DockerComposeLauncher()
    launcher.compose_file = args.file
    launcher.dev_mode = args.dev
    launcher.resolve_active_compose_files()
    launcher.resolve_secrets()
    try:
        summary = run(launcher, "revert", revert_manifest=args.manifest)
    except PermissionsError as exc:
        print(f"✖ {exc}", file=sys.stderr)
        return 1
    counts = totals(summary)
    print(f"✔ Restored {counts['reverted']} entries; {counts['skipped']} changed since the grant and were left alone.")
    return 1 if counts["errors"] else 0
