"""Name the likely cause of a service that failed a deploy, and the next step.

A failed health check used to end with a state line and raw log lines, which
left the operator to work out why. The patterns here cover the failures seen on
DjangoLux stacks; anything else gets only the generic next steps.
"""
import re
from typing import Iterable, List, Optional, Tuple

_ANSI = re.compile(r"\x1b\[[0-9;?]*[A-Za-z]")
#: Compose's log prefix, ``worker-1  | ``.
_LOG_PREFIX = re.compile(r"^[A-Za-z0-9_.-]+-\d+\s+\|\s?")
#: Python's traceback marker lines (``~~~~^^``): they point at text, they say nothing.
_CARET = re.compile(r"^[\s~^]*$")
_FRAME = re.compile(r'^\s*(File "|Traceback \(most recent call last\)|\.\.\.)')
_EXCEPTION = re.compile(
    r"^(?:[A-Za-z_][\w.]*(?:Error|Exception|Exit|Interrupt|Warning|Failure)"
    r"|(?:[\w.]+\.)?(?:ImproperlyConfigured|DoesNotExist))\b")
#: Compose's message for a failed lifecycle hook; the tail is the hook's last output line.
_HOOK = re.compile(r'service "([^"]+)" (pre_start|post_start)\[\d+\] exited with code (\d+)(?::[ \t]*(.*))?$')
#: What Compose appends to that output.
_RETAINED = re.compile(r"\s*\(hook container \S+ retained for inspection\)\s*$")
#: The headings of ``manage.py check`` that stop a command, and one finding under them.
_CHECK_HEADING = re.compile(r"^(CRITICALS|ERRORS):$")
_CHECK_FINDING = re.compile(r"^(\S+): \(([\w.]+)\) (.+)$")
#: Where the logs begin that ``collect_service_diagnostics`` adds to a failure.
_LOGS_SECTION = re.compile(r"^(\S+) logs:$")
_DID_NOT_START = " did not start"
#: ``SubprocessRunner``'s own word on a command it ended.
_TIMED_OUT = re.compile(r"^Command timed out after ")
#: Longest reason for one line of a card, a record or a status file.
REASON_LIMIT = 400

_CAUSES = (
    (
        re.compile(r"No module named '?([A-Za-z0-9_.]+)'?"),
        lambda m, svc: (
            f"its image has no Python module '{m.group(1)}'. If {svc} is left over from "
            "an older release (Decrees 2.2 dropped Celery), remove it from compose.yml or "
            "run `./start.sh check --fix`; otherwise rebuild the image with that module."
        ),
    ),
    (
        re.compile(r"exec format error", re.I),
        lambda m, svc: "its image was built for another CPU architecture than this host.",
    ),
    (
        re.compile(r"executable file not found|exec: .*: not found|No such file or directory: '?/", re.I),
        lambda m, svc: "its command or entrypoint does not exist in the image.",
    ),
    (
        re.compile(r"address already in use", re.I),
        lambda m, svc: "a port it listens on is already taken by another process or container.",
    ),
    (
        re.compile(r"(could not connect to server|connection to server at .* failed|OperationalError).*", re.I),
        lambda m, svc: "it cannot reach the database: check that `db` is healthy and the POSTGRES_* values match.",
    ),
    (
        re.compile(r"(Error \d+ connecting to|ConnectionError).*redis|redis.*(Connection refused|ConnectionError)", re.I),
        lambda m, svc: "it cannot reach Redis: check that `redis` is healthy and running.",
    ),
    (
        re.compile(r"relation \"[^\"]+\" does not exist|no such table|column .* does not exist", re.I),
        lambda m, svc: (
            "the database schema does not match this code: migrations have not run, or the "
            "image is older than the database."
        ),
    ),
    (
        re.compile(r"ImproperlyConfigured|SECRET_KEY", re.I),
        lambda m, svc: "its settings are incomplete: check the secrets file (.secrets/.env).",
    ),
    (
        re.compile(r"Permission denied", re.I),
        lambda m, svc: (
            "it cannot read or write a file it needs. For a non-root DjangoLux image, "
            "`./start.sh check --fix` grants access (app-permissions)."
        ),
    ),
)


def likely_cause(service: str, logs: str, exit_code: Optional[str] = None) -> str:
    """One sentence on why ``service`` failed, or "" when nothing matches."""
    for pattern, explain in _CAUSES:
        match = pattern.search(logs or "")
        if match:
            return f"Likely cause: {explain(match, service)}"
    if str(exit_code or "").strip() == "137":
        return "Likely cause: it was killed (exit 137), usually for running out of memory."
    return ""


def next_steps(services: Iterable[str]) -> str:
    """What the operator can do now about the failed ``services``."""
    names: List[str] = [name for name in dict.fromkeys(services) if name]
    if not names:
        return ""
    joined = ",".join(names)
    return (
        "Next steps:\n"
        f"- read more of the log: ./start.sh logs {' '.join(names)}\n"
        f"- to deploy without {'it' if len(names) == 1 else 'them'} while you fix it, add "
        f"COMPOSER_EXCLUDE_SERVICES={joined} to the secrets file (.secrets/.env); Composer then "
        "leaves it out of `up` and the health check"
    )


def _clean(line: str) -> str:
    return _RETAINED.sub("", _LOG_PREFIX.sub("", _ANSI.sub("", line))).strip()


def uninformative(line: str) -> bool:
    """A blank line, a traceback caret line or a traceback frame line."""
    line = _clean(line)
    return not line or bool(_CARET.match(line)) or bool(_FRAME.match(line))


def _check_error(lines: List[str]) -> Tuple[int, str]:
    """``(index, text)`` of the last refusal of Django's system check: ``dlux.W201: …``, or ``(-1, "")``."""
    for index in reversed(range(len(lines))):
        if not _CHECK_HEADING.match(lines[index]):
            continue
        for line in lines[index + 1:]:
            found = _CHECK_FINDING.match(line)
            if found:
                where = "" if found.group(1) == "?" else f"{found.group(1)}: "
                return index, f"{found.group(2)}: {where}{found.group(3)}"
    return -1, ""


def error_line(text: str) -> str:
    """The exception or the failed system check ``text`` ends with, or ""."""
    lines = [_clean(line) for line in (text or "").splitlines()]
    index, check = _check_error(lines)
    for later in reversed(range(index + 1, len(lines))):
        if _EXCEPTION.match(lines[later]):
            return lines[later]
    return check


def meaningful_line(text: str) -> str:
    """The last line of ``text`` that says what went wrong (R2-002, R2-126).

    The last exception line (``AttributeError: …``) or failed system check when
    there is one, else the last line that is neither blank, a caret line
    (``~~~~^^``) nor a frame line.
    """
    said = error_line(text)
    if said:
        return said
    lines = [_clean(line) for line in (text or "").splitlines()]
    for line in reversed(lines):
        if not uninformative(line):
            return line
    return ""


def hook_failures(text: str) -> List[str]:
    """Services whose Compose ``pre_start``/``post_start`` hook failed, in order."""
    found: List[str] = []
    for line in (text or "").splitlines():
        match = _HOOK.search(_clean(line))
        if match and match.group(1) not in found:
            found.append(match.group(1))
    return found


def start_reason(text: str) -> str:
    """One line on why Compose could not start the services, from its whole output, or "".

    Compose prints a failed hook's output behind the hook's line, so the reason
    is read there; without a failed hook it is Compose's own last word.
    """
    lines = (text or "").splitlines()
    for index in reversed(range(len(lines))):
        match = _HOOK.search(_clean(lines[index]))
        if match:
            service, hook, code, first = match.groups()
            said = meaningful_line("\n".join([first or "", *lines[index + 1:]]))
            return f"{service}{_DID_NOT_START}: " + (said or f"its {hook} step ended with exit code {code}")
    if lines and _TIMED_OUT.match(lines[-1].strip()):
        return lines[-1].strip()
    return meaningful_line(text)


def failure_reason(detail: str) -> str:
    """The one line of a failure's ``detail`` that belongs on a card or in a record.

    A failed start carries its reason on the first line (``failure_detail``). A
    failed health check names the services there, so the error their logs end
    with is added.
    """
    lines = [_clean(line) for line in (detail or "").splitlines()]
    while lines and not lines[0]:
        lines.pop(0)
    if not lines:
        return ""
    reason = lines[0]
    if reason.endswith(":") and len(lines) > 1:
        reason = f"{reason} {lines[1].lstrip('- ')}"
    if _DID_NOT_START not in reason:
        for index, line in enumerate(lines):
            section = _LOGS_SECTION.match(line)
            if not section:
                continue
            end = next((at for at in range(index + 1, len(lines)) if not lines[at]), len(lines))
            said = error_line("\n".join(lines[index + 1:end]))
            if said and said not in reason:
                reason = f"{reason.rstrip('.')}. {section.group(1)}: {said}"
                break
    return reason if len(reason) <= REASON_LIMIT else reason[:REASON_LIMIT - 1].rstrip() + "…"


def clarify_hook_lines(text: str) -> str:
    """Give each failed-hook line the hook's meaningful line instead of a caret or nothing.

    Compose quotes only the hook's last output line, which for a Python
    traceback is the caret line under the failing call. The meaningful line is
    taken from what follows in ``text`` (Compose and the logs print it there).
    """
    lines = (text or "").splitlines()
    result = []
    for index, line in enumerate(lines):
        match = _HOOK.search(_clean(line))
        if match and uninformative(match.group(4) or ""):
            reason = meaningful_line("\n".join(lines[index + 1:index + 40]))
            head = line[:line.find(match.group(0)) + len(match.group(0)) - len(match.group(4) or "")].rstrip()
            head = head[:-1] if head.endswith(":") else head
            line = f"{head}: {reason}" if reason else head
        result.append(line)
    return "\n".join(result)
