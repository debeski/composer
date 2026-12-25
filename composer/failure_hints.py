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
_CHECK_FINDING = re.compile(r"^(.+?): (?:\(([\w.]+)\) )?(.+)$")
#: Where the list of refusals ends: what follows are warnings, never the reason.
_CHECK_END = re.compile(r"^([A-Z]+S:$|System check identified )")
_CHECK_FAILED = re.compile(r"SystemCheckError: System check identified some issues:$")
#: The container Compose keeps of a failed start-up step.
_KEPT_CONTAINER = re.compile(r"\(hook container ([0-9a-f]{6,64}) retained for inspection\)")
#: In a database's own words, quoted parts are names, addresses and values of rows.
_DATABASE_ERROR = re.compile(
    r"\bdjango\.db\.|\bpsycopg|\b(?:Operational|Programming|Integrity|Data)Error\b|\b(?:FATAL|PANIC|ERROR):  |connection to server at "
    # DjangoLux's migrator prints "MIGRATE FAILED: " and the bare message; psycopg's classes and the commonest messages.
    r"|\bFAILED: |[a-z]Violation\b|duplicate key value|violates [a-z -]+ constraint|invalid input syntax|could not create unique index")
#: A quoted value, also one whose end was cut off; the apostrophe of "isn't" opens none.
_QUOTED = re.compile(r"\"[^\"]*(?:\"|$)|(?<![A-Za-z]{2})'[^']*(?:'|$)|(?<=\)=)\([^)]*(?:\)|$)")
#: The lines PostgreSQL adds below its error: a row, a statement. Django's own "HINT:" has one space after it.
_DATABASE_DETAIL = re.compile(r"^(.*?\b(?:(?:DETAIL|CONTEXT|STATEMENT|LINE \d+):(?=\s)|(?:HINT|QUERY):(?=  ))).*")
_ADDRESS = re.compile(r"\b\d{1,3}(?:\.\d{1,3}){3}\b")
_DID_NOT_START = " did not start"
#: Killed by the kernel: the container's main process, and one under DjangoLux's supervisor, which returns -9.
KILLED = frozenset({"137", "247"})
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
        re.compile(r"address already in use|Connection in use: ", re.I),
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
        re.compile(r"\bout of memory\b|^MemoryError|Cannot allocate memory", re.I | re.M),
        lambda m, svc: "it ran out of memory.",
    ),
    (
        re.compile(r"No space left on device", re.I),
        lambda m, svc: "the disk is full.",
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
    code = str(exit_code or "").strip()
    if code in KILLED:
        return f"Likely cause: it was killed (exit {code}), usually for running out of memory."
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


def one_line(text) -> str:
    """``text`` on one line. The spaces inside a line stay: PostgreSQL's own lines are known by them."""
    return " ".join(line.strip() for line in str(text or "").splitlines() if line.strip())


def _clean(line: str) -> str:
    return _RETAINED.sub("", _LOG_PREFIX.sub("", _ANSI.sub("", line))).strip()


def uninformative(line: str) -> bool:
    """A blank line, a traceback caret line or a traceback frame line."""
    line = _clean(line)
    return not line or line.startswith("HINT:") or bool(_CARET.match(line)) or bool(_FRAME.match(line))


def _check_error(lines: List[str]) -> Tuple[int, str]:
    """``(index, text)`` of the last refusal of Django's system check: ``dlux.W201: …``, or ``(-1, "")``."""
    for index in reversed(range(len(lines))):
        if not _CHECK_HEADING.match(lines[index]):
            continue
        for line in lines[index + 1:]:
            if _CHECK_END.match(line):
                break
            found = _CHECK_FINDING.match(line)
            if found and found.group(1) != "HINT":
                where = "" if found.group(1) == "?" else found.group(1)
                return index, ": ".join(part for part in (found.group(2), where, found.group(3)) if part)
    return -1, ""


def error_line(text: str) -> str:
    """The exception or the failed system check ``text`` ends with, or ""."""
    lines = [_clean(line) for line in (text or "").splitlines()]
    index, check = _check_error(lines)
    for later in reversed(range(index + 1, len(lines))):
        if _EXCEPTION.match(lines[later]) and not _CHECK_FAILED.search(lines[later]):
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


def kept_container(text: str) -> str:
    """The container Compose kept of the last failed start-up step, or ""."""
    return (_KEPT_CONTAINER.findall(text or "") or [""])[-1]


def with_step_log(text: str, log: str) -> str:
    """``text`` ending with the failed step's own log in place of the few lines Compose quotes of it.

    Compose quotes the last ten lines. A refused system check names its error
    first and its warnings after it, so the reason is what gets cut off.
    """
    found = _last_hook(text)
    if found is None or not (log or "").strip():
        return text
    match = found[0]
    return f'{text}\nservice "{match.group(1)}" {match.group(2)}[0] exited with code {match.group(3)}:\n{log}'


def service_reason(service: str, log: str, exit_code: Optional[str] = None) -> str:
    """Why ``service`` failed, from its own ``log``: its error, a known cause, else its last word."""
    said = error_line(log)
    if not said:
        said = likely_cause(service, log, exit_code).removeprefix("Likely cause: ")
    if not said and meaningful_line(log):
        said = f"its log ends with: {meaningful_line(log)}"
    return said


def public_text(text: str) -> str:
    """``text`` for a file anyone may read: no addresses, and no names or values from the database."""
    lines = []
    for line in str(text or "").splitlines():
        line = _DATABASE_DETAIL.sub(r"\1 […]", _ADDRESS.sub("[address]", _ANSI.sub("", line)))
        lines.append(_QUOTED.sub("[…]", line) if _DATABASE_ERROR.search(line) else line)
    return "\n".join(lines)


def _last_hook(text: str):
    """``(match, output lines)`` of the last failed hook in ``text``, or None.

    Compose prints a failed hook's output behind and below the hook's own line.
    """
    lines = (text or "").splitlines()
    for index in reversed(range(len(lines))):
        match = _HOOK.search(_clean(lines[index]))
        if match:
            return match, [_RETAINED.sub("", line) for line in [match.group(4) or "", *lines[index + 1:]]]
    return None


def hook_output(text: str, limit: int = 60) -> str:
    """What the failed start-up step said, at most its last ``limit`` lines, or ""."""
    found = _last_hook(text)
    if found is None:
        return ""
    match, output = found
    said = "\n".join([line for line in output if line.strip()][-limit:])
    return f"{match.group(1)}, {match.group(2)} step, exit code {match.group(3)}:\n{said}".rstrip()


def start_reason(text: str) -> str:
    """One line on why Compose could not start the services, from its whole output, or "".

    A failed hook's reason is read from its output; without one it is Compose's
    own last word.
    """
    found = _last_hook(text)
    if found is not None:
        match, output = found
        service, step, code = match.group(1), match.group(2), match.group(3)
        said, last = error_line("\n".join(output)), meaningful_line("\n".join(output))
        if not said:
            # Its last line may only say how far it came.
            said = f"its {step} step " + (
                f"was killed (exit code {code}), usually for running out of memory" if code in KILLED
                else f"ended with exit code {code}")
            if last:
                said += f", after: {last}"
        return f"{service}{_DID_NOT_START}: {said}"
    lines = (text or "").splitlines()
    if lines and _TIMED_OUT.match(lines[-1].strip()):
        return lines[-1].strip()
    return meaningful_line(text)


def failure_reason(detail: str) -> str:
    """The one line of a failure's ``detail`` that belongs on a card or in a record: its first.

    ``failure_detail`` and the health check put the reason there.
    """
    lines = [_clean(line) for line in (detail or "").splitlines()]
    while lines and not lines[0]:
        lines.pop(0)
    if not lines:
        return ""
    reason = lines[0]
    if reason.endswith(":") and len(lines) > 1:
        reason = f"{reason} {lines[1].lstrip('-✖ ')}"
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
