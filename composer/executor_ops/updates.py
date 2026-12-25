"""The writes that change the deployment: a recovery deploy, the inline DjangoLux swap, `check --fix` in a sibling container, and the detached update of the resident pair."""

import os
import sys
from typing import Dict, Tuple

from .. import package_report
from . import child_process
from .child_process import _capture


def _run_recovery(operation_id: str, force: bool) -> Tuple[int, str]:
    # Mirrors the agent's current recovery path (a scoped update pipeline; the
    # version gate still rejects downgrades). Recovery semantics beyond parity
    # are out of scope for this security relocation.
    env = child_process._op_env(operation_id)
    argv = [sys.executable, "-m", "composer", "update"]
    if force:
        argv.append("--force")
    return child_process._run(argv, env)


def _run_dlux_package_apply(operation_id: str, payload: Dict) -> Tuple[int, str]:
    """Swap in a release the agent already fetched and verified.

    Nothing here reaches the network: the wheel is on the runtime volume and the
    digest it must hash to arrived over the socket. Exit 3 (rollback also
    unhealthy) travels back to the agent unchanged — a caller that retries on
    failure must not retry that one.
    """
    return _run_dlux_package(operation_id, [
        "update",
        "--version", payload["version"],
        "--staged-wheel", payload["filename"],
        "--staged-sha256", payload["sha256"],
    ])


def _run_dlux_package_rollback(operation_id: str) -> Tuple[int, str]:
    return _run_dlux_package(operation_id, ["rollback"])


def _run_dlux_package(operation_id: str, args) -> Tuple[int, str]:
    """`composer dlux …`, reporting its steps on the runtime volume; a failure's detail is its one-line reason."""
    env = child_process._op_env(operation_id)
    status_file = env.get("COMPOSER_STATUS_FILE") or child_process.DEPLOY_STATUS_FILE
    exit_code, detail = child_process._run(
        [sys.executable, "-m", "composer", "dlux", *args, "--status-file", status_file], env)
    if exit_code:
        # The whole line: what the child printed may be cut, and the status file is for anyone to read.
        result = package_report.read_result(os.path.dirname(status_file), operation_id=operation_id)
        detail = str(result.get("message") or "") or detail
    return exit_code, detail


def _run_check_fix(operation_id: str, payload: Dict) -> Tuple[int, str]:
    """Apply `check --fix` in a sibling container that can write the project.

    Both resident services mount the project read-only — deliberately, and this
    does not change that. The executor holds the Docker socket, so it starts a
    short-lived container from its own image with the project mounted rw, the
    same shape `composer dlux update` already uses to reach the runtime volume.

    The digest DjangoLux previewed is re-checked HERE, from this process's
    read-only view, before anything is started: a repair must never be written
    against files the operator did not see.
    """
    import os

    from ..dlux_runtime_access import secret_flags, self_image
    from ..launcher import DockerComposeLauncher
    from ..ops import compose_digest

    launcher = DockerComposeLauncher()
    launcher.compose_file = None
    launcher.dev_mode = False
    launcher.resolve_active_compose_files()
    if compose_digest(launcher) != payload["compose_digest"]:
        return 2, (
            "The deployment files changed since the preview, so the repair was not "
            "applied. Run the preview again and review the new changes."
        )

    project_dir = os.getcwd()
    argv = [
        "docker", "run", "--rm",
        "-v", f"{project_dir}:{project_dir}:rw",
        "-v", "/var/run/docker.sock:/var/run/docker.sock",
        "-w", project_dir,
        *secret_flags(project_dir=project_dir),
        self_image(_capture), "check", "--fix", "-y", "--resident-apply",
    ]
    return child_process._run(argv, child_process._op_env(operation_id))


# The helper runs `composer agent update` and then writes the DjangoLux run's
# ack and result itself. It has to: that update recreates composer-agent AND
# composer-executor, so neither process survives to report the outcome.
_AGENT_UPDATE_SCRIPT = r"""
umask 0002
python -m composer agent update
code=$?
python - "$OPS_TOKEN" "$code" <<'PYEOF'
import datetime, json, os, sys, tempfile

token, code = sys.argv[1], int(sys.argv[2])
state = "/opt/dlux-runtime/state"
now = datetime.datetime.now(datetime.timezone.utc).isoformat()
error = "" if code == 0 else f"The resident Composer update failed (exit {code})."
result = {
    "schema_version": 1, "token": token, "operation": "agent-update",
    "exit_code": code, "error": error, "findings": [], "finished_at": now,
}
ack = {
    "token": token, "operation": "agent-update",
    "exit_code": code, "error": error, "finished_at": now,
}
for name, payload in (("ops-result.json", result), ("ops-request.json.ack", ack)):
    # A random, exclusively created temp name: a fixed one on this shared
    # volume could be a planted symlink.
    fd, tmp = tempfile.mkstemp(dir=state, prefix="." + name + ".", suffix=".tmp")
    os.fchmod(fd, 0o664)
    with os.fdopen(fd, "w", encoding="utf-8") as handle:
        handle.write(json.dumps(payload, sort_keys=True) + "\n")
    os.replace(tmp, os.path.join(state, name))
PYEOF
"""


def _run_agent_update(operation_id: str, payload: Dict) -> Tuple[int, str]:
    """Start the detached helper that replaces the resident pair.

    Returns as soon as the helper is running: this process is one of the two
    containers it is about to recreate, so waiting for it would mean waiting to
    be killed. `--volumes-from` gives the helper this container's mounts (the
    project and the runtime volume); the project is then mounted read-write over
    it, as for `check --fix`, so the pin can be written.
    """
    import socket

    from ..dlux_runtime_access import self_image

    ok, out, err = _capture([
        "docker", "run", "-d", "--rm",
        "--volumes-from", socket.gethostname(),
        # Over the inherited read-only project mount: `agent update` writes the
        # verified pin into .composer-image and the generated block.
        "-v", f"{os.getcwd()}:{os.getcwd()}:rw",
        "-v", "/var/run/docker.sock:/var/run/docker.sock",
        "-w", os.getcwd(),
        "-e", f"OPS_TOKEN={payload['token']}",
        "-e", "COMPOSER_ASSUME_YES=1",
        "--entrypoint", "sh",
        self_image(_capture), "-c", _AGENT_UPDATE_SCRIPT,
    ])
    if not ok:
        return 1, (err or out or "The resident Composer update could not be started.").strip()[:1000]
    return 0, ""
