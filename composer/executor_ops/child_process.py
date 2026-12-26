"""Running a Composer child or a Docker command from the executor: the environment that keeps the resident services out, the output copied to the log, and the one line that says why it failed."""

import os
import re
import subprocess
import sys
from collections import deque
from typing import Tuple

from .. import package_report, request_files
from ..failure_hints import error_line, failure_reason
from ..output_utils import strip_terminal_controls
from ..service_selection import join_service_list, parse_service_list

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


def _capture(argv) -> Tuple[bool, str, str]:
    try:
        proc = subprocess.run(argv, capture_output=True, text=True, timeout=30)
    except (OSError, subprocess.SubprocessError) as exc:
        return False, "", str(exc)
    return proc.returncode == 0, proc.stdout, proc.stderr
