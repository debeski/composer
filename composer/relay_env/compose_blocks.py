"""Reads the x-environment block and smtp-relay's environment from the Compose text: entries, anchors and where a line may be added."""

from __future__ import annotations

import re
from typing import Any, Dict, List, Optional, Tuple

from ..worker_migration import _span

SERVICE = "smtp-relay"
RELAY_MODULES = ("dlux.smtp_relay", "tools.smtp_relay")
INSERT_AFTER = "DEFAULT_FROM_EMAIL"

_X_ENVIRONMENT = re.compile(r"^x-environment:[ \t]*(?:&([\w-]+))?[ \t]*(?:#.*)?$")
_ANCHOR_LINE = re.compile(r"^[ \t]+&([\w-]+)[ \t]*(?:#.*)?$")
_ENTRY = re.compile(r"^([ \t]+)(<<|[A-Za-z_][A-Za-z0-9_]*)[ \t]*:(?:[ \t]+(.*?))?[ \t]*$")
_ENVIRONMENT = re.compile(r"^    environment:[ \t]*(.*?)[ \t]*$")
_SERVICE_KEY = re.compile(r"^    [A-Za-z0-9_.-]+:")


def _indent(line: str) -> int:
    return len(line) - len(line.lstrip(" \t"))


def _content(line: str) -> str:
    return line.rstrip("\r\n")


def _scalar(raw: Optional[str]) -> Optional[str]:
    """A one-line YAML scalar's text, or None for anything else (a block, a flow, an escape)."""
    raw = (raw or "").strip()
    if not raw:
        return ""
    if raw[0] in "\"'":
        quote = raw[0]
        end = raw.find(quote, 1)
        if end < 0 or "\\" in raw[1:end]:
            return None
        rest = raw[end + 1:].strip()
        if rest and not rest.startswith("#"):
            return None
        return raw[1:end]
    if raw[0] in "[{|>&*!":
        return None
    value = re.split(r"[ \t]+#", raw, maxsplit=1)[0].strip()
    return value


def _anchor_block(lines: List[str]) -> Optional[Dict[str, Any]]:
    """The ``x-environment`` block: its anchor, entries and where an entry may be added."""
    for index, line in enumerate(lines):
        match = _X_ENVIRONMENT.match(_content(line))
        if match:
            break
    else:
        return None
    anchor = match.group(1)
    entries: Dict[str, Tuple[int, Optional[str]]] = {}
    indent = None
    last_entry_end = None
    insert_after = None
    position = index + 1
    while position < len(lines):
        text = _content(lines[position])
        stripped = text.strip()
        if stripped and _indent(text) == 0 and not stripped.startswith("#"):
            break
        if not stripped or stripped.startswith("#"):
            position += 1
            continue
        if anchor is None and indent is None and _ANCHOR_LINE.match(text):
            anchor = _ANCHOR_LINE.match(text).group(1)
            position += 1
            continue
        entry = _ENTRY.match(text)
        if entry and (indent is None or len(entry.group(1)) == indent):
            indent = len(entry.group(1))
            entries[entry.group(2)] = (position, _scalar(entry.group(3)))
            last_entry_end = position
            if entry.group(2) == INSERT_AFTER:
                insert_after = position
        elif indent is not None and _indent(text) > indent:
            last_entry_end = position
            if insert_after is not None and insert_after == position - 1:
                insert_after = position
        else:
            return None
        position += 1
    if anchor is None or indent is None:
        return None
    return {
        "anchor": anchor,
        "entries": entries,
        "indent": " " * indent,
        "insert": (insert_after if insert_after is not None else last_entry_end) + 1,
    }


def _relay_block(lines: List[str], contents: str) -> Optional[Dict[str, Any]]:
    """``smtp-relay``'s environment entries and merged anchors, or None when no service runs the relay."""
    span = _span(contents, SERVICE)
    if span is None:
        return None
    first = contents[:span[0]].count("\n")
    last = first + contents[span[0]:span[1]].count("\n")
    block = lines[first:last]
    if not any(module in "".join(block) for module in RELAY_MODULES):
        return None
    relay: Dict[str, Any] = {"environment": None, "entries": {}, "merges": set(), "problem": ""}
    for offset, line in enumerate(block):
        match = _ENVIRONMENT.match(_content(line))
        if not match:
            continue
        if match.group(1) and not match.group(1).startswith("#"):
            relay["problem"] = "smtp-relay's environment is not a block mapping"
            return relay
        relay["environment"] = first + offset
        indent = None
        for position in range(first + offset + 1, last):
            text = _content(lines[position])
            stripped = text.strip()
            if not stripped or stripped.startswith("#"):
                continue
            if _indent(text) <= 4 or _SERVICE_KEY.match(text):
                break
            entry = _ENTRY.match(text)
            if not entry or (indent is not None and len(entry.group(1)) != indent):
                relay["problem"] = "smtp-relay's environment is not a block mapping"
                return relay
            indent = len(entry.group(1))
            if entry.group(2) == "<<":
                relay["merges"].update(re.findall(r"\*([\w-]+)", entry.group(3) or ""))
            else:
                relay["entries"][entry.group(2)] = (position, _scalar(entry.group(3)))
        break
    if relay["environment"] is None:
        relay["problem"] = "smtp-relay has no environment"
    return relay
