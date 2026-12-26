"""Finds the brace blocks of a generated proxy file by their opening line: the media routes and the maintenance page's routes, as text offsets."""

from __future__ import annotations

import re


def _block(text: str, opening: "re.Pattern[str]", start: int = 0):
    """``(start, end, indent)`` of the first brace block whose opening line matches, or None.

    ``end`` is the offset just past the line that closes it. Braces inside
    quotes or comments are not expected in the generated proxy files.
    """
    match = opening.search(text, start)
    if not match:
        return None
    depth, position = 0, match.start()
    line_start = text.rfind("\n", 0, match.start()) + 1
    indent = re.match(r"[ \t]*", text[line_start:]).group(0)
    while position < len(text):
        char = text[position]
        if char == "#":
            position = text.find("\n", position)
            if position < 0:
                return None
            continue
        if char == "{":
            depth += 1
        elif char == "}":
            depth -= 1
            if depth == 0:
                end = text.find("\n", position)
                return line_start, (len(text) if end < 0 else end + 1), indent
        position += 1
    return None


def _caddy_media_routes(text: str):
    """The public and private ``/media/`` handle blocks of a generated Caddyfile (either may be None)."""
    return (
        _block(text, re.compile(r"^[ \t]*handle @public_media \{[ \t]*$", re.M)),
        _block(text, re.compile(r"^[ \t]*handle /media/\* \{[ \t]*$", re.M)),
    )


def _caddy_maintenance_routes(text: str):
    """The maintenance asset route and the 502/503/504 page block (either may be None)."""
    errors = _block(text, re.compile(r"^[ \t]*handle_errors \{[ \t]*$", re.M))
    down = _block(text, re.compile(r"^[ \t]*handle @down \{[ \t]*$", re.M), errors[0]) if errors else None
    return _block(text, re.compile(r"^[ \t]*handle /_dlux/maintenance/\* \{[ \t]*$", re.M)), down


def _nginx_only_refuses(block: str) -> bool:
    """Is this location nothing but a refusal? It sends no file, so it needs no header."""
    body = re.sub(r"#[^\n]*", "", block)
    inside = body[body.index("{") + 1:body.rindex("}")]
    said = [part.strip() for part in inside.split(";") if part.strip()]
    said = [part for part in said if part.split()[0] not in ("access_log", "log_not_found", "error_log")]
    return bool(said) and all(re.fullmatch(r"return\s+[45]\d\d(\s.*)?|deny\s+all", part, re.S) for part in said)


def _nginx_media_locations(text: str) -> list:
    """Every ``/media/`` location block that serves something, in order: neither the backups refusal nor another one."""
    found, start = [], 0
    pattern = re.compile(r"^[ \t]*location (?:\^~ )?/media/(?!dlux_backups/)\S* \{", re.M)
    while (block := _block(text, pattern, start)) is not None:
        if not _nginx_only_refuses(text[block[0]:block[1]]):
            found.append(block)
        start = block[1]
    return found


def _nginx_maintenance_locations(text: str):
    return (
        _block(text, re.compile(r"^[ \t]*location = /dlux-maintenance\.html \{", re.M)),
        _block(text, re.compile(r"^[ \t]*location \^~ /_dlux/maintenance/ \{", re.M)),
    )
