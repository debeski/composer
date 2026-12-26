"""Moves commands and mounts of the project's old local tools/ package to the modules DjangoLux ships, and names the DjangoLux version they need."""

import re

from .compose_blocks import _service_block_span, _service_names


def _unquote(value: str) -> str:
    value = str(value or "").strip()
    if len(value) >= 2 and value[0] == value[-1] and value[0] in "'\"":
        return value[1:-1]
    return value


def _is_local_tools_mount(source: str, target: str) -> bool:
    source = _unquote(source).rstrip("/")
    target = _unquote(target).rstrip("/")
    normalized_source = source.replace("\\", "/")
    return target in {
        "/app/tools",
        "/app/tools/smtp-relay",
        "/app/tools/smtp_relay",
        "/app/smtp-relay",
        "/app/smtp_relay",
    } and (
        normalized_source == "./tools"
        or normalized_source == "../tools"
        or normalized_source.endswith("/tools")
        or normalized_source.endswith("/tools/smtp-relay")
        or normalized_source.endswith("/tools/smtp_relay")
    )


def _volume_item_is_local_tools_mount(lines: list[str]) -> bool:
    first = lines[0].strip()
    if first.startswith("- "):
        value = first[2:].split("#", 1)[0].strip()
        short = _unquote(value)
        if ":" in short:
            parts = short.split(":")
            for index in range(1, len(parts)):
                if _is_local_tools_mount(":".join(parts[:index]), parts[index]):
                    return True

    source = target = kind = ""
    for line in lines:
        match = re.search(r"(?m)^\s+(source|target|type):\s*(.*?)\s*$", line)
        if not match:
            continue
        key, value = match.group(1), match.group(2).split("#", 1)[0].strip()
        if key == "source":
            source = value
        elif key == "target":
            target = value
        elif key == "type":
            kind = _unquote(value)
    return bool(source and target and kind in {"", "bind"} and _is_local_tools_mount(source, target))


#: The first line past a service's list: a key of the service, with or without a value on its line.
_AFTER_LIST = re.compile(r"^ {0,4}[^\s#-]")


def _drop_local_tools_mounts_from_service(block: str) -> str:
    lines = block.splitlines(keepends=True)
    output = []
    index = 0
    while index < len(lines):
        if not re.match(r"^    volumes:[ \t]*$", lines[index]):
            output.append(lines[index])
            index += 1
            continue

        header = lines[index]
        index += 1
        kept = []
        removed = False
        while index < len(lines) and not _AFTER_LIST.match(lines[index]):
            if re.match(r"^      -", lines[index]):
                item = [lines[index]]
                index += 1
                while (
                    index < len(lines)
                    and not re.match(r"^      -", lines[index])
                    # A comment at the depth of a key belongs to what follows, not to the mount.
                    and not re.match(r"^ {0,4}[^\s-]", lines[index])
                ):
                    item.append(lines[index])
                    index += 1
                if _volume_item_is_local_tools_mount(item):
                    removed = True
                else:
                    kept.extend(item)
            else:
                kept.append(lines[index])
                index += 1

        if not removed or any(re.match(r"^      -", line) for line in kept):
            output.append(header)
            output.extend(kept)
        else:
            # A deeper comment could end up inside a block text above.
            output.extend(line for line in kept if re.match(r"^ {0,4}#", line))
    return "".join(output)


def _drop_local_tools_mounts(contents: str) -> str:
    updated = contents
    spans = []
    for service in _service_names(contents):
        span = _service_block_span(contents, service)
        if span is not None:
            spans.append(span)
    for start, end in sorted(spans, reverse=True):
        block = updated[start:end]
        rewritten = _drop_local_tools_mounts_from_service(block)
        if rewritten != block:
            updated = updated[:start] + rewritten + updated[end:]
    return updated


def _runtime_migration_floor(contents: str) -> tuple[int, int, int]:
    floor = (0, 0, 0)
    if "tools.dlux_runtime_supervisor" in contents or "/app/tools" in contents:
        floor = max(floor, DLUX_PACKAGED_RUNTIME_MIN)
    if "tools.smtp_relay" in contents or "/app/tools/smtp" in contents:
        floor = max(floor, DLUX_SMTP_RELAY_MIN)
    return floor


# First dlux releases that ship modules old scaffolds used to run from local
# tools/. The migration must only be applied to an image at or above the module
# it needs, or the compose would point at imports the image lacks.
DLUX_PACKAGED_RUNTIME_MIN = (1, 6, 2)
DLUX_SMTP_RELAY_MIN = (1, 7, 0)


def _migrate_dlux_updater_command(contents: str, project_slug: str) -> str:
    """Point existing runtime references at the packaged DjangoLux runtime.

    The supervisor moved into the dlux package. Pre-1.6.2 scaffolds also mounted
    the project's local ``tools/`` package into containers at ``/app/tools``;
    that mount must go once compose commands import ``dlux.updater.supervisor``.
    Existing dlux-updater services get the pre-migration ``dlux_reconcile`` guard
    so a stale pinned release can't wedge the boot chain behind a maintenance
    screen.
    """
    migrated = contents.replace("tools.dlux_runtime_supervisor", "dlux.updater.supervisor")
    migrated = migrated.replace("tools.smtp_relay", "dlux.smtp_relay")
    migrated = _drop_local_tools_mounts(migrated)
    if "  dlux-updater:\n" in migrated and "dlux_reconcile" not in migrated:
        migrated = migrated.replace(
            "python manage.py migrator && exec python manage.py dlux_update_worker",
            "python manage.py dlux_reconcile; python manage.py migrator "
            "&& exec python manage.py dlux_update_worker",
        )
    return migrated
