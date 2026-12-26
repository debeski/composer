"""Finds services, networks and single keys in the text of a generated Compose file. Every transform here edits the text through these, as Composer has no YAML library."""

import re
from typing import Dict

COMPOSER_UPDATER_START = "  # Composer-as-updater start"
COMPOSER_UPDATER_END = "  # Composer-as-updater end"
COMPOSER_AGENT_START = "  # DjangoLux Composer agent start"
COMPOSER_AGENT_END = "  # DjangoLux Composer agent end"


class AgentInstallError(RuntimeError):
    pass


def _service_names(contents: str) -> set[str]:
    match = re.search(r"(?ms)^services:\s*\n(.*?)(?=^volumes:\s*$|^networks:\s*$|\Z)", contents)
    if not match:
        raise AgentInstallError("Could not find a standard top-level Compose services block.")
    return set(re.findall(r"(?m)^  ([A-Za-z0-9_-]+):\s*$", match.group(1)))


def _declared_networks(contents: str) -> set[str]:
    match = re.search(r"(?ms)^networks:\s*\n(.*?)(?=^\S|\Z)", contents)
    if not match:
        return set()
    return set(re.findall(r"(?m)^  ([A-Za-z0-9_-]+):\s*$", match.group(1)))


def _block_bodies(block: str) -> Dict[str, str]:
    entries = list(re.finditer(r"(?m)^  ([A-Za-z0-9_-]+):[ \t]*$", block))
    bodies: Dict[str, str] = {}
    for index, entry in enumerate(entries):
        end = entries[index + 1].start() if index + 1 < len(entries) else len(block)
        bodies[entry.group(1)] = block[entry.start() : end]
    return bodies


def _service_networks(body: str) -> list[str]:
    match = re.search(r"(?ms)^    networks:[ \t]*\n((?:^      -[ \t]+\S+[ \t]*\n?)+)", body)
    if not match:
        return []
    return re.findall(r"(?m)^      -[ \t]+(\S+)[ \t]*$", match.group(1))


def _environment_value(body: str, key: str) -> str:
    match = re.search(rf'(?m)^      {re.escape(key)}:[ \t]*"?(.*?)"?[ \t]*$', body)
    return match.group(1) if match else ""


def _generated_block_span(contents: str):
    """(start, end) of the generated Composer resident block, or None."""
    if COMPOSER_AGENT_START not in contents or COMPOSER_AGENT_END not in contents:
        return None
    start = contents.index(COMPOSER_AGENT_START)
    return start, contents.index(COMPOSER_AGENT_END, start) + len(COMPOSER_AGENT_END)


def _service_block_span(contents: str, service: str):
    """(start, end) of a service's block in the services section, or None."""
    section = re.search(r"(?ms)^services:\s*\n(.*?)(?=^volumes:\s*$|^networks:\s*$|\Z)", contents)
    if not section:
        return None
    header = re.search(rf"(?m)^  {re.escape(service)}:[ \t]*$", contents)
    if not header or not (section.start() <= header.start() < section.end()):
        return None
    nxt = re.search(r"(?m)^  [A-Za-z0-9_-]+:[ \t]*$", contents[header.end():section.end()])
    end = header.end() + nxt.start() if nxt else section.end()
    return header.start(), end


def _drop_empty_key(block: str, key: str) -> str:
    """Remove a service's ``key:`` when nothing is left under it, which Compose refuses. A list may start at the depth
    of its key."""
    return re.sub(
        rf"(?m)^    {re.escape(key)}:[ \t]*\n"
        r"(?=(?: {0,4}#.*\n|[ \t]*\n)*(?: {0,4}[^\s#-]| {0,4}(?:#.*)?\Z))",
        "", block,
    )


def _drop_depends_on_entry(block: str, service: str) -> str:
    """Remove one `depends_on` entry, and the key itself if it empties."""
    entry = re.compile(
        rf"(?m)^      {re.escape(service)}:[ \t]*\n(?:^        \S.*\n)*"
    )
    return _drop_empty_key(entry.sub("", block), "depends_on")
