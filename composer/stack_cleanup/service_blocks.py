"""Finds and removes whole service blocks in the text of a Compose file. Holds the error every stack migration raises."""

import re
from typing import Iterable

OBSOLETE_SERVICES = frozenset({"db-backup", "db_backup", "pgadmin"})


class StackCleanupError(RuntimeError):
    pass


def _services_section(contents: str) -> tuple[list[str], int, int, int]:
    lines = contents.splitlines(keepends=True)
    start = next(
        (
            index
            for index, line in enumerate(lines)
            if re.fullmatch(r"services:\s*(?:#.*)?(?:\r?\n)?", line)
        ),
        -1,
    )
    if start < 0:
        raise StackCleanupError("Could not find the top-level Compose services block.")

    end = len(lines)
    for index in range(start + 1, len(lines)):
        line = lines[index]
        if line.strip() and not line.lstrip().startswith("#") and not line[0].isspace():
            end = index
            break

    indents = []
    for line in lines[start + 1 : end]:
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        match = re.match(r"^( +)[A-Za-z0-9_.-]+:", line)
        if match:
            indents.append(len(match.group(1)))
    if not indents:
        return lines, start, end, 0
    return lines, start, end, min(indents)


def defines_service(texts: Iterable[str], name: str) -> bool:
    """Whether a Compose file has a block for ``name``; Compose does not show one behind an inactive profile."""
    def in_file(text: str) -> bool:
        try:
            return bool(remove_obsolete_service_blocks(text, {name})[1])
        except StackCleanupError:  # no services in it: only volumes, or an include
            return False

    return any(in_file(text) for text in texts)


def remove_obsolete_service_blocks(contents: str, services=None) -> tuple[str, set[str]]:
    """Strip whole service blocks. ``services`` defaults to OBSOLETE_SERVICES.

    Callers pass an explicit set for a removal that is conditional rather than
    unconditional — retiring `dlux-updater` is only correct once the project
    image ships a DjangoLux that hands its updates to Composer.
    """
    names = sorted(OBSOLETE_SERVICES if services is None else services)
    if not names:
        return contents, set()
    lines, section_start, section_end, service_indent = _services_section(contents)
    if not service_indent:
        return contents, set()

    targets: list[tuple[int, int, str]] = []
    header = re.compile(
        rf"^ {{{service_indent}}}({'|'.join(re.escape(name) for name in names)}):(?:\s.*)?(?:\r?\n)?$"
    )
    for index in range(section_start + 1, section_end):
        match = header.match(lines[index])
        if not match:
            continue
        block_end = index + 1
        while block_end < section_end:
            line = lines[block_end]
            if line.strip():
                indent = len(line) - len(line.lstrip())
                if indent <= service_indent and (
                    line.lstrip().startswith("#") or not line[0].isspace() or ":" in line
                ):
                    break
            block_end += 1
        targets.append((index, block_end, match.group(1)))

    if not targets:
        return contents, set()

    removed = {name for _, _, name in targets}
    skipped = {
        index
        for block_start, block_end, _ in targets
        for index in range(block_start, block_end)
    }
    return "".join(line for index, line in enumerate(lines) if index not in skipped), removed


def _top_level_mapping_keys(contents: str, section_name: str) -> set[str]:
    lines = contents.splitlines()
    header = next(
        (
            index
            for index, line in enumerate(lines)
            if re.fullmatch(rf"{re.escape(section_name)}:\s*(?:#.*)?", line)
        ),
        -1,
    )
    if header < 0:
        return set()
    section = []
    for line in lines[header + 1 :]:
        if line.strip() and not line.lstrip().startswith("#") and not line[0].isspace():
            break
        if line.strip() and not line.lstrip().startswith("#"):
            section.append(line)
    indents = [
        len(match.group(1))
        for line in section
        if (match := re.match(r"^( +)[A-Za-z0-9_.-]+:", line))
    ]
    if not indents:
        return set()
    indent = min(indents)
    return {
        match.group(1)
        for line in section
        if (
            match := re.match(
                rf"^ {{{indent}}}([A-Za-z0-9_.-]+):",
                line,
            )
        )
    }
