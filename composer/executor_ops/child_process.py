"""Running a Composer child or a Docker command from the executor: the environment that keeps the resident services out, the output copied to the log, and the lock refusal kept for the panel."""

import os
import subprocess
import sys
from typing import Tuple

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


#: The start of the operation lock's refusal (``check_lock``), forwarded to the panel.
_LOCK_REFUSAL = "Another Composer operation is running for this project"


def _run(argv, env) -> Tuple[int, str]:
    """Run a Composer child; its output still goes to this executor's log.

    A failure's detail is the child's operation-lock refusal when it printed one,
    so the panel shows who holds the lock instead of "executor operation failed"
    (R2-078). Nothing else of the output is forwarded.
    """
    try:
        proc = subprocess.Popen(argv, env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                text=True, errors="replace")
    except OSError as exc:
        return 127, f"Composer process could not start: {exc}"
    detail = ""
    with proc.stdout:
        for line in proc.stdout:
            sys.stdout.write(line)
            sys.stdout.flush()
            found = line.find(_LOCK_REFUSAL)
            if found >= 0 and not detail:
                detail = line[found:].strip()[:1500]
    code = proc.wait()
    return code, detail if code else ""


def _capture(argv) -> Tuple[bool, str, str]:
    try:
        proc = subprocess.run(argv, capture_output=True, text=True, timeout=30)
    except (OSError, subprocess.SubprocessError) as exc:
        return False, "", str(exc)
    return proc.returncode == 0, proc.stdout, proc.stderr
