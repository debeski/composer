"""The worker service as text: copied from celery with the worker command, healthcheck, boot gate and init containers. What is left of celery runs the project's own tasks."""

from __future__ import annotations

import re
from typing import List

from .service_entries import (
    _inline_value, _KEY, _leading_comments_start, _services, _span, _split_block, CELERY, WORKER, WorkerMigrationError,
)

# The generated schema 5 worker, as DjangoLux's scaffold writes it.
WORKER_COMMAND = """\
    # DjangoLux's task worker: queued tasks and DLUX_TASK_SCHEDULE, including
    # the write-side loop dlux.tasks.dlux_state_tick (small JSON writes on the
    # runtime volume, which is why this service mounts it rw).
    command: ["python", "-m", "dlux.updater.supervisor", "--", "python", "manage.py", "dlux_worker"]
    # dlux_worker lets running tasks finish for up to 25 s after SIGTERM.
    stop_grace_period: 30s
"""
WORKER_HEALTHCHECK = """\
    healthcheck:
      test: ["CMD", "python", "manage.py", "dlux_worker", "--check"]
      interval: 30s
      timeout: 10s
      retries: 3
      start_period: 40s
"""
BOOT_GATE = """\
      # This is the service that applies migrations. pre_start remains the fast
      # path; `apply` is what covers the restart-policy restart Compose skips it
      # on, where web and worker would otherwise both wait for a migration
      # nothing was left to run.
      DLUX_BOOT_GATE: "apply"
"""
CELERY_NOTE = """\
    # The project's own Celery tasks. DjangoLux runs its tasks in `worker` and
    # deprecates Celery for project tasks; the runtime mount stays read-write for
    # relay requests from project tasks.
"""
_GATE = re.compile(r"""^      (?:-[ \t]*)?DLUX_BOOT_GATE[ \t]*[:=][ \t]*["']?([A-Za-z]*)["']?[ \t]*$""")
_RESTART_ENV = re.compile(
    r"""(?m)^([ \t]+COMPOSER_AGENT_RESTART_SERVICES:[ \t]*)(["']?)([^"'\n]*?)\2[ \t]*$"""
)


def _read_write_runtime(text: str) -> str:
    text = text.replace("dlux_runtime:/opt/dlux-runtime:ro", "dlux_runtime:/opt/dlux-runtime:rw")
    return re.sub(r"(?m)^(\s+- static:/app/staticfiles):ro$", r"\1:rw", text)


def _with_boot_gate(text: str) -> str:
    """The environment entry, with ``DLUX_BOOT_GATE`` set to ``apply``."""
    lines = text.splitlines(keepends=True)
    for index, line in enumerate(lines):
        match = _GATE.match(line.rstrip("\n"))
        if match:
            if match.group(1) != "apply":
                lines[index] = (
                    "      - DLUX_BOOT_GATE=apply\n" if "=" in line.split("#")[0]
                    else '      DLUX_BOOT_GATE: "apply"\n'
                )
            return "".join(lines).replace(
                "web and celery would otherwise", "web and worker would otherwise"
            )
    key_index = next(i for i, line in enumerate(lines) if _KEY.match(line))
    if _inline_value(text):
        raise WorkerMigrationError(
            "celery's environment is not a block mapping or list; add the worker service by hand."
        )
    body = lines[key_index + 1:]
    if any(line.startswith("      - ") for line in body):
        return "".join(lines[: key_index + 1]) + "      - DLUX_BOOT_GATE=apply\n" + "".join(body)
    insert_at = key_index + 1
    while insert_at < len(lines) and lines[insert_at].startswith("      <<:"):
        insert_at += 1
    return "".join(lines[:insert_at]) + BOOT_GATE + "".join(lines[insert_at:])


def _without_apply_gate(text: str) -> str:
    """The environment entry minus ``DLUX_BOOT_GATE: apply`` and its comment."""
    lines = text.splitlines(keepends=True)
    for index, line in enumerate(lines):
        match = _GATE.match(line.rstrip("\n"))
        if match and match.group(1) == "apply":
            start = index
            while start > 0 and lines[start - 1].startswith("      #"):
                start -= 1
            return "".join(lines[:start] + lines[index + 1:])
    return text


def _with_restart_label(entries: List[List[str]]) -> None:
    for entry in entries:
        if entry[0] != "labels":
            continue
        if "org.dlux.restart" in entry[1] or _inline_value(entry[1]):
            return
        if "\n      - " in entry[1]:
            entry[1] += "      - org.dlux.restart=safe\n"
        else:
            entry[1] += '      org.dlux.restart: "safe"\n'
        return
    after = next((i + 1 for i, entry in enumerate(entries) if entry[0] == "restart"), 1)
    entries.insert(after, ["labels", '    labels:\n      org.dlux.restart: "safe"\n'])


def _worker_block(entries: List[List[str]]) -> str:
    """``worker``, copied from celery's entries."""
    applies = any(key == "pre_start" for key, _ in entries)
    worker: List[List[str]] = []
    for key, text in entries:
        # A container name must be unique; the others are replaced below.
        if key in {"container_name", "hostname", "healthcheck", "stop_grace_period"}:
            continue
        if key == "command":
            text = WORKER_COMMAND
        elif key == "volumes":
            text = _read_write_runtime(text)
            if "dlux_runtime" not in text:
                text += "      - dlux_runtime:/opt/dlux-runtime:rw\n"
        elif key == "environment" and applies:
            text = _with_boot_gate(text)
        worker.append([key, text])
    if not any(key == "volumes" for key, _ in worker):
        raise WorkerMigrationError("celery declares no volumes; add the worker service by hand.")
    _with_restart_label(worker)
    at = next((i for i, (key, _) in enumerate(worker) if key in {"depends_on", "networks"}), len(worker))
    worker.insert(at, ["healthcheck", WORKER_HEALTHCHECK])
    return f"  {WORKER}:\n" + "".join(text for _, text in worker)


def _project_celery(entries: List[List[str]]) -> List[List[str]]:
    """celery for project tasks: no init containers, gated like web."""
    kept: List[List[str]] = []
    for key, text in entries:
        if key == "pre_start":
            continue
        if key == "environment":
            text = _without_apply_gate(text)
        elif key == "command" and "dlux_state_tick" not in text:
            text = CELERY_NOTE + text
        elif key == "command":
            text = CELERY_NOTE + "".join(
                line for line in text.splitlines(keepends=True) if not line.startswith("    #")
            )
        kept.append([key, text])
    return kept


def with_restart_target(contents: str) -> str:
    """``worker`` in ``COMPOSER_AGENT_RESTART_SERVICES``, right after ``web``."""

    def add(match):
        names = [name.strip() for name in match.group(3).split(",") if name.strip()]
        if WORKER in names:
            return match.group(0)
        names.insert(names.index("web") + 1 if "web" in names else 0, WORKER)
        quote = match.group(2)
        return f"{match.group(1)}{quote}{','.join(names)}{quote}"

    return _RESTART_ENV.sub(add, contents)


def migrate_compose(contents: str) -> str:
    """The base compose file with ``worker`` added; unchanged when it already has one."""
    services = _services(contents)
    if WORKER in services or CELERY not in services:
        return contents
    if "dlux-updater" in services:
        raise WorkerMigrationError(
            "'dlux-updater' must be retired into init containers before 'worker' is added."
        )
    start, end = _span(contents, CELERY)
    header, entries, trailer = _split_block(contents[start:end])
    if not any(key == "command" for key, _ in entries):
        raise WorkerMigrationError("celery declares no command; add the worker service by hand.")
    worker = _worker_block(entries)
    celery = header + "".join(text for _, text in _project_celery(entries))
    lead = _leading_comments_start(contents, start)
    updated = (
        contents[:lead] + worker + "\n" + contents[lead:start] + celery + trailer + contents[end:]
    )
    return with_restart_target(updated)


def migrate_dev_override(contents: str) -> str:
    """compose.dev.yml with celery's override mirrored for ``worker``."""
    services = _services(contents)
    if WORKER in services or CELERY not in services:
        return contents
    start, end = _span(contents, CELERY)
    _header, entries, _trailer = _split_block(contents[start:end])
    worker = f"  {WORKER}:\n" + "".join(
        _read_write_runtime(text) if key == "volumes" else text for key, text in entries
    )
    worker = worker.replace(
        "celery hosts the update worker, so it needs", "worker runs the update tasks, so it needs"
    )
    lead = _leading_comments_start(contents, start)
    return contents[:lead] + worker + "\n" + contents[lead:]
