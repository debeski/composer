"""Retires the dlux-updater service: its boot work becomes pre_start steps on worker, or on celery before stack schema 5."""

import re

from ..constants import POST_START_LABEL
from .compose_blocks import (
    _drop_depends_on_entry, _drop_empty_key, _service_block_span, _service_names, AgentInstallError,
)

# Markers the DjangoLux scaffold wrapped its updater service in, before 1.8.0
# retired it.
DLUX_UPDATER_START = "  # DjangoLux updater start"
DLUX_UPDATER_END = "  # DjangoLux updater end"

# The init containers a migrated stack gains, mirroring the 1.8.0 scaffold.
# Declared on worker (stack schema 5), else celery, never on web: a pre_start
# step inherits its service's mounts and
# dlux_reconcile writes the runtime pointer, which is read-only on web — there it
# swallows the error and no-ops forever. DLUX_BOOT_GATE=off is required because a
# step also inherits the entrypoint, whose gate waits on these very migrations.
DLUX_PRE_START_BLOCK = """    pre_start:
      - environment:
          DLUX_BOOT_GATE: "off"
        command: ["python", "-m", "dlux.updater.supervisor", "--no-watch", "--", "python", "manage.py", "dlux_reconcile"]
      - environment:
          DLUX_BOOT_GATE: "off"
        command: ["sh", "-c", "python -m dlux.updater.supervisor --no-watch -- python manage.py migrator ${DLUX_MIGRATOR_FLAGS:-}"]
"""


def init_container_host(services) -> str:
    """The service that carries DjangoLux's init containers: `worker` from stack
    schema 5, `celery` before it."""
    return "worker" if "worker" in services else "celery"


def _drop_label(block: str, name: str) -> str:
    """``block`` without the label, written as a key or as a list item, over one or more lines."""
    kept = []
    depth = None
    for line in block.splitlines(True):
        indent = len(line) - len(line.lstrip())
        if depth is not None and line.strip() and indent > depth:
            continue
        found = re.match(rf"""(      |[ ]+- )["']?{re.escape(name)}["']?[ ]*[:=]""", line)
        depth = indent if found else None
        if not found:
            kept.append(line)
    return "".join(kept)


def _transform_to_init_containers(contents: str, project_slug: str) -> str:
    """Retire the dlux-updater service in favour of Compose init containers.

    DjangoLux 1.8.0 hands update execution to Composer, which left that service
    with only boot work — runtime reconcile and migrations — and small JSON
    writes the task schedule now carries. Both become `pre_start` steps on the
    task service (`init_container_host`), so Compose enforces the ordering and a
    failed migration stops the stack instead of half-starting it.

    A no-op when the stack has already been migrated, so `check --fix` may call
    it unconditionally.
    """
    services = _service_names(contents)
    host = init_container_host(services)
    span = _service_block_span(contents, host)
    if span is None:
        raise AgentInstallError(
            "No 'worker' or 'celery' service found; the DjangoLux init containers "
            "have nowhere to run."
        )
    if "dlux-updater" not in services and "    pre_start:" in contents[span[0]:span[1]]:
        return contents

    updated = contents
    if "dlux-updater" in services:
        if DLUX_UPDATER_START in updated and DLUX_UPDATER_END in updated:
            start = updated.index(DLUX_UPDATER_START)
            end = updated.index(DLUX_UPDATER_END, start) + len(DLUX_UPDATER_END) + 1
            updated = updated[:start] + updated[end:]
        else:
            from ..stack_cleanup import remove_obsolete_service_blocks

            updated, removed = remove_obsolete_service_blocks(updated, {"dlux-updater"})
            if "dlux-updater" not in removed:
                raise AgentInstallError(
                    "Could not locate a removable 'dlux-updater' service block."
                )

    # Nothing may still declare a dependency on the removed service.
    for name in _service_names(updated):
        span = _service_block_span(updated, name)
        if span is None:
            continue
        block = updated[span[0]:span[1]]
        rewritten = _drop_depends_on_entry(block, "dlux-updater")
        if rewritten != block:
            updated = updated[:span[0]] + rewritten + updated[span[1]:]

    # The migrator moved ahead of the health gate, so the post-start hook that
    # ran it afterwards would now be a second, redundant migrator run.
    web = _service_block_span(updated, "web")
    if web is not None:
        block = updated[web[0]:web[1]]
        stripped = _drop_label(block, POST_START_LABEL)
        stripped = re.sub(r"(?m)^    post_start:[ \t]*\n(?:^(?:      .*)?\n)*", "", stripped)
        stripped = _drop_empty_key(stripped, "labels")
        updated = updated[:web[0]] + stripped + updated[web[1]:]

    span = _service_block_span(updated, host)
    block = updated[span[0]:span[1]]
    if "    pre_start:" not in block:
        anchor = re.search(r"(?m)^    volumes:[ \t]*$", block)
        if not anchor:
            raise AgentInstallError(f"The '{host}' service declares no volumes block.")
        block = block[:anchor.start()] + DLUX_PRE_START_BLOCK + block[anchor.start():]
    # The steps write the runtime pointer and collect static.
    block = block.replace("dlux_runtime:/opt/dlux-runtime:ro", "dlux_runtime:/opt/dlux-runtime:rw")
    block = re.sub(r"(?m)^(      - static:/app/staticfiles):ro$", r"\1:rw", block)
    updated = updated[:span[0]] + block + updated[span[1]:]
    return updated
