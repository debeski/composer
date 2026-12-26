"""The redacted tail of one service's logs, or of every service merged into one timeline."""

from __future__ import annotations

from ..agent_protocol import redact_text
from ..output_utils import strip_terminal_controls
from .documents import MAX_MESSAGE_CHARS
from .services import _compose_target, _requested_service, _stack_launcher

#: Lines a log request may ask for, and the characters a result may carry back.
LOG_LINES_DEFAULT = 200
LOG_LINES_MAX = 1000
MAX_LOG_CHARS = 60000
#: Docker's answers for a container that went away between Compose listing it and reading it.
_VANISHED_CONTAINER = ("dead or marked for removal", "no such container")
#: Seconds before the one retry of such a read: long enough for Docker to finish the removal.
LOGS_RETRY_DELAY = 1.0


def _merge_logs(text: str, lines: int) -> str:
    """`docker compose logs --timestamps` for several services, as one timeline.

    Each service's tail arrives in its own block; sorting on the timestamp makes
    them one stream, and only the newest ``lines`` of it are kept.
    """
    entries = []
    for raw in (text or "").splitlines():
        service, sep, rest = raw.partition("|")
        if not sep:
            continue
        stamp, _space, message = rest.strip().partition(" ")
        entries.append((stamp, service.strip(), message))
    entries.sort(key=lambda entry: entry[0])
    width = max((len(service) for _stamp, service, _message in entries), default=0)
    return "\n".join(f"{service.ljust(width)} | {message}" for _stamp, service, message in entries[-lines:])


def _read_logs(launcher, service: str, lines: int) -> str:
    """The redacted tail of one service's logs, or of all of them merged; capped.

    The Docker half of ``logs-tail``, run where the Docker socket is. A read that
    fails because a container vanished under it (a recreate during an update) is
    asked once more; any other failure is reported as it is.
    """
    args = (["logs", "--no-color", "--no-log-prefix", "--tail", str(lines), service] if service
            else ["logs", "--no-color", "--timestamps", "--tail", str(lines)])
    ok, out, err = launcher.run_docker_compose(args, timeout=60)
    if not ok and any(sign in str(err or out or "").lower() for sign in _VANISHED_CONTAINER):
        # A recreate replaced the container Compose resolved; asking again by
        # service resolves the one that replaced it.
        import time

        time.sleep(LOGS_RETRY_DELAY)
        ok, out, err = launcher.run_docker_compose(args, timeout=60)
    if not ok:
        raise ValueError(redact_text(err or out or "Could not read the logs.")[:MAX_MESSAGE_CHARS])
    # `--no-color` drops Compose's own colours, not what a service printed (the
    # resident pair's progress lines erase and redraw with ESC[2K).
    out = strip_terminal_controls(out)
    # The newest lines are the point of a tail: trim from the front, after the
    # whole text is redacted.
    return redact_text(out if service else _merge_logs(out, lines), MAX_LOG_CHARS, keep="tail")


def _tail_logs(runtime, request) -> dict:
    """The last lines of one service's logs, or of all of them merged in time order."""
    from .. import executor_client

    every = not str(request.get("service") or "").strip()
    service = "" if every else _requested_service(runtime, request, restartable=False)
    try:
        lines = int(request.get("lines") or LOG_LINES_DEFAULT)
    except (TypeError, ValueError):
        lines = LOG_LINES_DEFAULT
    lines = max(1, min(LOG_LINES_MAX, lines))
    if executor_client.reads_via_executor():
        result = executor_client.read("logs_tail", {**_compose_target(runtime), "service": service, "lines": lines})
        text = redact_text(strip_terminal_controls(result.get("logs")), MAX_LOG_CHARS, keep="tail")
    else:
        text = _read_logs(_stack_launcher(runtime), service, lines)
    return {"exit_code": 0, "service": service, "lines": lines, "logs": text, "findings": []}
