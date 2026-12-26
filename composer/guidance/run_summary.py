"""The end of a --fix run: what is healthy now, what still needs the operator with the next command or step by hand, and what was skipped."""

from __future__ import annotations

import re
import sys
from typing import Any, Dict, List, Mapping, Optional, Sequence

from .. import stack_files

# Lifecycle fixes are what was done to the stack, not a finding made healthy.
_LIFECYCLE = {"fix:recreate", "fix:recreate-resident", "fix:remove-services", "fix:secrets"}
_START_SH = re.compile(r"'(\./start\.sh[^']*)'")
_SERVICE_PROBLEM = re.compile(
    r"(?:^|; )([A-Za-z0-9_.-]+) (?:keeps restarting|is unhealthy|never started|has stopped)"
)
#: There is no log to read: a start makes the container.
_NO_CONTAINER = re.compile(r"(?:^|; )[A-Za-z0-9_.-]+ has no container")
#: As a command to run, not as in "so that check --fix does not deploy".
_REPAIR_ADVISED = re.compile(r"['`][^'`]*check --fix[^'`]*['`]|\./start\.sh check --fix")
_REPAIR = "./start.sh check --fix"
_DOCS = "docs/check.md"
#: The step of a text that names none.
_LOOK_AGAIN = "./start.sh check"


# --- The end-of-run summary -------------------------------------------------------


def next_command(entry: Mapping[str, Any]) -> str:
    """The one ``./start.sh`` command that is the operator's next step for ``entry``."""
    message = str(entry.get("message") or "")
    if entry.get("name") == "services":
        services = _SERVICE_PROBLEM.findall(message)
        if services:
            return "./start.sh logs " + " ".join(dict.fromkeys(services))
        if _NO_CONTAINER.search(message):
            return "./start.sh"
    text = f"{entry.get('fix') or ''} {message}"
    found = [match for match in _START_SH.finditer(text) if "<" not in match.group(1)]
    advised = _REPAIR_ADVISED.search(text)
    repair = advised.start() if advised else -1
    # The first step the text names comes first: "Run 'composer check --fix' …, then
    # './start.sh'" needs the repair before the restart.
    if repair >= 0 and (not found or repair < found[0].start()):
        return "./start.sh check --fix"
    if found:
        return found[0].group(1)
    return _LOOK_AGAIN


def next_step(entry: Mapping[str, Any], *, ran: bool, manual: str = "") -> str:
    """The operator's next step for ``entry`` once a ``--fix`` run is over.

    After a run that was not declined, sending the operator back to ``check
    --fix`` for a finding it left goes in a circle: the repair ran and did not
    clear it, or there is none for this form of it. The step by hand is named
    instead: the finding's own ``manual``, or its repair's, or the doc section.
    A finding whose only advice is ``check`` gets its step by hand too, and so
    does one whose own step by hand ends in the command (edit, then restart).
    """
    command = next_command(entry)
    own = str(entry.get("manual") or "")
    manual = own or manual or ""
    if own and str(entry.get("fix") or "").startswith(stack_files.NOT_HERE):
        return own
    if manual and (command == "./start.sh check" or (own and command in own)):
        return manual
    if not ran or command != _REPAIR:
        return command
    if manual:
        return manual
    name = str(entry.get("name") or "")
    name = name[len("fix:"):] if name.startswith("fix:") else name
    return f"by hand, as {_DOCS} describes for {name}: check --fix cannot repair it"


def summary(
    results: Sequence[Mapping[str, Any]],
    fixes: Sequence[Mapping[str, Any]],
    skipped: Sequence[Mapping[str, str]],
    *,
    before: Optional[Mapping[str, str]] = None,
    declined: bool = False,
) -> Dict[str, List]:
    """``{"healthy": [name], "still": [(name, command)], "skipped": [(name, command)]}`` for a ``--fix`` run.

    ``declined``: the operator answered no, so ``check --fix`` is still the way forward.
    """
    before = before or {}
    ran = not declined
    manuals = {
        str(entry.get("name") or ""): str(entry.get("manual") or "")
        for entry in fixes if entry.get("manual")
    }
    now = {entry.get("name"): entry.get("level") for entry in results}
    # A repair counts once its finding reads OK (or has gone); one that still warns still needs you.
    healthy = [
        str(entry["name"])[len("fix:"):] for entry in fixes
        if entry.get("level") == "ok" and str(entry.get("name", "")).startswith("fix:")
        and entry["name"] not in _LIFECYCLE and now.get(str(entry["name"])[len("fix:"):], "ok") == "ok"
    ]
    healthy += [
        str(entry["name"]) for entry in results
        if entry.get("level") == "ok" and before.get(entry["name"]) not in (None, "ok")
    ]
    healthy = list(dict.fromkeys(healthy))
    skipped_names = {entry["name"] for entry in skipped}
    still: Dict[str, str] = {}
    # A repair that failed says what to do; its finding beside it would say that there is none.
    explained = {str(entry.get("name") or "")[len("fix:"):] for entry in fixes
                 if entry.get("level") != "ok" and not entry.get("manual") and next_command(entry) != _LOOK_AGAIN}
    for entry in results:
        name = str(entry.get("name") or "")
        if entry.get("level") != "ok" and name not in healthy and name not in skipped_names and name not in explained:
            manual = manuals.get(f"fix:{name}") or manuals.get(name, "")
            still.setdefault(name, next_step(entry, ran=ran, manual=manual))
    for entry in fixes:
        name = str(entry.get("name") or "")
        if name[len("fix:"):] in still and next_command(entry) == _LOOK_AGAIN and not entry.get("manual"):
            continue  # it names no step, and its finding above does
        if entry.get("level") != "ok" and name[len("fix:"):] not in skipped_names:
            still.setdefault(name, next_step(entry, ran=ran))
    return {
        "healthy": healthy,
        "still": list(still.items()),
        "skipped": [(entry["name"], entry["command"]) for entry in skipped],
    }


def print_summary(report: Optional[Mapping[str, List]], stream=None) -> None:
    out = stream or sys.stdout
    if not report:
        return
    lines: List[str] = []
    if report.get("healthy"):
        lines.append(f"Healthy now: {', '.join(report['healthy'])}.")
    if report.get("still"):
        lines.append("Still needs you:")
        lines += [f"  - {name}: {command}" for name, command in report["still"]]
    if report.get("skipped"):
        lines.append("Skipped by your choice:")
        lines += [f"  - {name}: {command}" for name, command in report["skipped"]]
    if lines:
        print("\n" + "\n".join(lines), file=out)
