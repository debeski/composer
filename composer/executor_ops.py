"""The executor's real operation handler.

Runs ``restart`` / ``recovery_deploy`` with Docker authority, mirroring the
agent's existing child-op invocation exactly — only the process performing it
moves. Restart re-enforces the protected/allowlist policy here (the executor is
the authority; it never trusts the agent to have checked).

``dlux_package_apply`` / ``dlux_package_rollback`` are the inline DjangoLux swap.
They run entirely offline: the agent staged the wheel on the runtime volume and
sent the digest it must hash to (see composer/dlux_package_stage.py).
"""

import os
import re
import subprocess
import sys
from collections import deque
from typing import Dict, Tuple

from . import executor_protocol as proto
from . import package_report, request_files, update_policy
from .failure_hints import error_line, failure_reason
from .output_utils import strip_terminal_controls
from .service_selection import (
    PROTECTED_LIFECYCLE_SERVICES,
    PROTECTED_RESTART_SERVICES,
    join_service_list,
    parse_service_list,
)

# Resident/self services the executor always excludes from an op it drives.
_SELF_EXCLUDED = (
    "composer-agent",
    "composer-executor",
    "composer-updater",
    "docker-socket-proxy",
)


def _op_env(operation_id: str) -> dict:
    env = os.environ.copy()
    env["COMPOSER_OPERATION_ID"] = operation_id
    excluded = parse_service_list(env.get("COMPOSER_EXCLUDE_SERVICES"))
    for service in _SELF_EXCLUDED:
        if service not in excluded:
            excluded.append(service)
    env["COMPOSER_EXCLUDE_SERVICES"] = join_service_list(excluded)
    return env


#: What stands above the reason on Composer's error screen, and Docker's own refusal.
_HEADING = re.compile(r"^Failed to (restart|start) containers$")
_DOCKER_SAID = re.compile(r"^(docker: |Error response from daemon: )")
#: Where the resident block puts the shared deploy status when it does not say so itself.
DEPLOY_STATUS_FILE = "/opt/dlux-runtime/state/deploy-status.json"
#: The start of the operation lock's refusal (``check_lock``), forwarded to the panel.
_LOCK_REFUSAL = "Another Composer operation is running for this project"


def _run(argv, env) -> Tuple[int, str]:
    """Run a Composer child; its output still goes to this executor's log.

    A failure's detail is one line and never empty: the child's operation-lock
    refusal when it printed one, so the panel shows who holds the lock (R2-078),
    else what the child itself reported (``_said``).
    """
    try:
        proc = subprocess.Popen(argv, env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                text=True, errors="replace")
    except OSError as exc:
        return 127, f"Composer process could not start: {exc}"
    detail, tail = "", deque(maxlen=200)
    with proc.stdout:
        for line in proc.stdout:
            tail.append(line)
            sys.stdout.write(line)
            sys.stdout.flush()
            found = line.find(_LOCK_REFUSAL)
            if found >= 0 and not detail:
                detail = line[found:].strip()[:1500]
    code = proc.wait()
    return code, (detail or _said("".join(tail), code, env)) if code else ""


def _said(output: str, code: int, env) -> str:
    """Why a Composer child failed: its status record, else the line it marks with ✖, else how it ended."""
    operation_id = env.get("COMPOSER_OPERATION_ID")
    record = request_files.read_object(env.get("COMPOSER_STATUS_FILE") or DEPLOY_STATUS_FILE, package_report.RESULT_BYTES)
    if operation_id and record.get("operation_id") == operation_id and record.get("status") == "failed" and record.get("error"):
        return failure_reason(record["error"])
    lines = [strip_terminal_controls(line).strip() for line in output.splitlines()]
    marked = [index for index, line in enumerate(lines) if line.startswith("✖")]
    if marked:
        said = lines[marked[-1]].lstrip("✖ ")
        if said in {"", "ERROR:"}:
            below = [line for line in lines[marked[-1] + 1:] if line]
            if len(below) > 1 and _HEADING.match(below[0]):
                below = below[1:]
            said = (below or [""])[0]
        if said:
            return failure_reason(said)
    refused = [line for line in lines if _DOCKER_SAID.match(line)]
    if refused:
        return failure_reason(refused[-1])
    if code < 0:
        return f"The Composer process was ended by signal {-code}."
    return failure_reason(error_line(output)) or f"The Composer process ended with exit code {code}."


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
    env = _op_env(operation_id)
    protected, allowed = _restart_policy(env)
    if service in protected:
        return 2, f"Service '{service}' is protected from remote recreation."
    if service not in allowed:
        return 2, f"Service '{service}' is not in COMPOSER_AGENT_RESTART_SERVICES."
    from .launcher import DockerComposeLauncher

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
    env = _op_env(operation_id)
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
    return _run(argv, env)


def _run_service_lifecycle(operation_id: str, service: str, action: str) -> Tuple[int, str]:
    """Start/stop an existing auxiliary container without changing its config."""
    env = _op_env(operation_id)
    protected, allowed = _restart_policy(env)
    if service in protected | PROTECTED_LIFECYCLE_SERVICES or service not in allowed:
        return 2, f"Service '{service}' is protected or not in COMPOSER_AGENT_RESTART_SERVICES."
    from .launcher import DockerComposeLauncher

    launcher = DockerComposeLauncher()
    launcher.resolve_active_compose_files()
    from .ops import _service_table

    row = next((row for row in _service_table(launcher=launcher) if row["name"] == service), None)
    if row is None or not row[f"can_{action}"]:
        return 2, f"Remote {action} is unavailable for '{service}' in its current state or because it is protected."
    ok, out, err = launcher.run_docker_compose([action, service], timeout=120)
    return (0, "") if ok else (1, (err or out or f"Could not {action} {service}.").strip()[-1000:])


def _run_recovery(operation_id: str, force: bool) -> Tuple[int, str]:
    # Mirrors the agent's current recovery path (a scoped update pipeline; the
    # version gate still rejects downgrades). Recovery semantics beyond parity
    # are out of scope for this security relocation.
    env = _op_env(operation_id)
    argv = [sys.executable, "-m", "composer", "update"]
    if force:
        argv.append("--force")
    return _run(argv, env)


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
    env = _op_env(operation_id)
    status_file = env.get("COMPOSER_STATUS_FILE") or DEPLOY_STATUS_FILE
    exit_code, detail = _run(
        [sys.executable, "-m", "composer", "dlux", *args, "--status-file", status_file], env)
    if exit_code:
        # The whole line: what the child printed may be cut, and the status file is for anyone to read.
        result = package_report.read_result(os.path.dirname(status_file), operation_id=operation_id)
        detail = str(result.get("message") or "") or detail
    return exit_code, detail


def _capture(argv) -> Tuple[bool, str, str]:
    try:
        proc = subprocess.run(argv, capture_output=True, text=True, timeout=30)
    except (OSError, subprocess.SubprocessError) as exc:
        return False, "", str(exc)
    return proc.returncode == 0, proc.stdout, proc.stderr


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

    from .dlux_runtime_access import secret_flags, self_image
    from .launcher import DockerComposeLauncher
    from .ops import compose_digest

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
    return _run(argv, _op_env(operation_id))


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

    from .dlux_runtime_access import self_image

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


SHORTENED_DIFF_NOTE = (
    "Diff shortened to fit the executor's reply: "
    "applying makes the whole change, not only the part shown."
)


def _fit_check_result(operation_id: str, report: Dict) -> Dict:
    """The ``deployment_check`` result, its repair diffs shortened until it fits a frame.

    Diffs are the part of the report that grows with the stack (each up to
    ``ops.MAX_DIFF_CHARS``), and a result over the frame limit cannot be sent at
    all. The longest diff gives way first, cut at a line end, and its repair's
    note says so. A report that still does not fit is answered by
    ``encode_result_frame`` with its size.
    """
    result = proto.build_result(operation_id, "succeeded")
    result["report"] = report
    repairs = [
        repair for repair in report.get("repairs") or []
        if isinstance(repair, dict) and isinstance(repair.get("diff"), str) and repair["diff"]
    ]
    while repairs:
        excess = proto.encoded_size(result) - proto.MAX_EXECUTOR_MESSAGE_BYTES
        if excess <= 0:
            break
        repair = max(repairs, key=lambda item: len(item["diff"]))
        note = str(repair.get("note") or "")
        if SHORTENED_DIFF_NOTE not in note:
            repair["note"] = f"{note}; {SHORTENED_DIFF_NOTE}" if note else SHORTENED_DIFF_NOTE
            continue
        kept = repair["diff"][: max(0, len(repair["diff"]) - excess)]
        repair["diff"] = kept[: kept.rfind("\n") + 1]
        if not repair["diff"]:
            repairs.remove(repair)
    return result


# How many RepoDigests an image read returns, and how long each may be.
_MAX_REPO_DIGESTS = 32
_MAX_REPO_DIGEST_CHARS = 300


def _compose_runtime(payload: Dict):
    """The runtime a read or check uses, or None when its file leaves the project."""
    from pathlib import Path
    from types import SimpleNamespace

    filename = payload.get("file") or None
    if filename and Path(filename).resolve().parent != Path.cwd().resolve():
        return None
    return SimpleNamespace(args=SimpleNamespace(file=filename, dev=payload.get("dev", False)))


def _read_services_state(operation_id: str, runtime) -> Dict:
    from .ops import _service_states, _stack_launcher

    result = proto.build_result(operation_id, "succeeded")
    result["services"] = _service_states(_stack_launcher(runtime))
    return result


def _fit_logs_result(operation_id: str, text: str) -> Dict:
    """A ``logs_tail`` result whose oldest lines give way until it fits one frame.

    JSON escapes non-ASCII text to six bytes a character, so a tail that is under
    the character cap can still be over the frame limit.
    """
    result = proto.build_result(operation_id, "succeeded")
    result["logs"] = text
    while text:
        excess = proto.encoded_size(result) - proto.MAX_EXECUTOR_MESSAGE_BYTES
        if excess <= 0:
            break
        text = text[max(1, excess // 6 + 1):]
        newline = text.find("\n")
        text = text[newline + 1:] if newline >= 0 else ""
        result["logs"] = text
    return result


def _read_logs_tail(operation_id: str, runtime, payload: Dict) -> Dict:
    from .ops import _read_logs, _service_states, _stack_launcher

    launcher = _stack_launcher(runtime)
    service = payload["service"]
    if service and service not in {row["name"] for row in _service_states(launcher)}:
        return proto.build_result(operation_id, "rejected", exit_code=2,
                                  detail=f"'{service}' is not a service of this deployment.")
    return _fit_logs_result(operation_id, _read_logs(launcher, service, payload["lines"]))


def _readable_images() -> set:
    """The images whose local digest the agent may ask for: the ones it checks."""
    return {
        value.strip()
        for value in (os.environ.get("WEB_IMAGE"), os.environ.get("COMPOSER_CHECK_IMAGE"))
        if value and value.strip()
    }


def _compose_images() -> set:
    from .watcher import _compose_check_images

    try:
        return set(_compose_check_images(""))
    except Exception:
        return set()


def _read_image_digests(operation_id: str, image: str) -> Dict:
    from .watcher import _docker_repo_digests

    if image not in _readable_images() and image not in _compose_images():
        return proto.build_result(operation_id, "rejected", exit_code=2,
                                  detail="That image is not one this deployment checks for updates.")
    digests = _docker_repo_digests(image)
    result = proto.build_result(operation_id, "succeeded")
    result["repo_digests"] = None if digests is None else [
        str(entry)[:_MAX_REPO_DIGEST_CHARS] for entry in digests[:_MAX_REPO_DIGESTS]
    ]
    return result


def _read_image_baked_dlux(operation_id: str, image: str) -> Dict:
    from .dlux_package_cli import read_baked_dlux

    if image not in _readable_images() and image not in _compose_images():
        return proto.build_result(operation_id, "rejected", exit_code=2,
                                  detail="That image is not one this deployment checks for updates.")
    result = proto.build_result(operation_id, "succeeded")
    result["baked_dlux_version"] = read_baked_dlux(image)[:64]
    return result


#: Executor ops the deployment update policy can refuse, and what each one is.
#: The executor is the Docker authority, so it refuses on its own reading of the
#: policy even when the agent asking it has been compromised.
_POLICY_OPS = {
    "recovery_deploy": update_policy.IMAGE_UPDATE,
    "agent_update": update_policy.COMPOSER_UPDATE,
    "dlux_package_apply": update_policy.INLINE_UPDATE,
}


def _policy_refusal(op: str) -> str:
    kind = _POLICY_OPS.get(op)
    if kind and not update_policy.allows(kind):
        return update_policy.refusal(kind)
    return ""


def default_operation_handler(request: Dict) -> Dict:
    """Map a validated executor request to a redacted typed result."""
    operation_id = request["operation_id"]
    op = request["op"]
    payload = request.get("payload", {})
    if op == "image_digests":
        return _read_image_digests(operation_id, payload["image"])
    if op == "image_baked_dlux":
        return _read_image_baked_dlux(operation_id, payload["image"])
    if op in ("deployment_check", "services_state", "logs_tail"):
        runtime = _compose_runtime(payload)
        if runtime is None:
            return proto.build_result(operation_id, "rejected", exit_code=2,
                                      detail="Compose file must stay within the project directory.")
        if op == "services_state":
            return _read_services_state(operation_id, runtime)
        if op == "logs_tail":
            return _read_logs_tail(operation_id, runtime, payload)
        from .ops import _run_check_local

        return _fit_check_result(operation_id, _run_check_local(runtime))
    refused = _policy_refusal(op)
    if refused:
        return proto.build_result(operation_id, "rejected", exit_code=update_policy.REFUSED_EXIT, detail=refused)
    if op in ("start", "stop"):
        exit_code, detail = _run_service_lifecycle(operation_id, payload["service"], op)
    elif op == "restart":
        exit_code, detail = _run_restart(operation_id, payload.get("service", ""))
    elif op == "recreate":
        exit_code, detail = _run_recreate(operation_id, payload.get("service", ""))
    elif op == "recovery_deploy":
        exit_code, detail = _run_recovery(operation_id, bool(payload.get("force")))
    elif op == "dlux_package_apply":
        exit_code, detail = _run_dlux_package_apply(operation_id, payload)
    elif op == "dlux_package_rollback":
        exit_code, detail = _run_dlux_package_rollback(operation_id)
    elif op == "check_fix":
        exit_code, detail = _run_check_fix(operation_id, payload)
    elif op == "agent_update":
        exit_code, detail = _run_agent_update(operation_id, payload)
    else:  # unreachable: validate_executor_request already rejected unknown ops
        return proto.build_result(operation_id, "rejected", exit_code=2, detail=f"Unsupported op: {op}")
    state = "succeeded" if exit_code == 0 else "failed"
    return proto.build_result(operation_id, state, exit_code=exit_code, detail=detail)
