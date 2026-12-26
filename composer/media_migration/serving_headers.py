"""How a stored file is served: which protective headers a private proxy file does not send, and adding them to the generated shape."""

from __future__ import annotations

import re

from ..maintenance_migration import MAINTENANCE_CSP
from ..stack_cleanup import StackCleanupError
from .generated_routes import (
    _NGINX_HEADER_LINES, caddy_media_snippet, CADDY_SNIPPET, DISPOSITION, MAINTENANCE_GAP, MEDIA_CSP_HEADER,
    MEDIA_HEADERS, nginx_media_maps,
)
from .proxy_blocks import (
    _block, _caddy_maintenance_routes, _caddy_media_routes, _nginx_maintenance_locations, _nginx_media_locations,
    _nginx_only_refuses,
)


def _caddy_snippet_headers(text: str) -> set:
    snippet = _block(text, re.compile(rf"^\({CADDY_SNIPPET}\) \{{[ \t]*$", re.M))
    if not snippet:
        return set()
    body = text[snippet[0]:snippet[1]]
    return {name for name in MEDIA_HEADERS if re.search(rf"^[ \t]*header\b[^\n]*\b{name}\b", body, re.M | re.I)}


def _headers_in(body: str, kind: str) -> set:
    directive = r"header" if kind == "caddy" else r"add_header"
    return {name for name in MEDIA_HEADERS if re.search(rf"^[ \t]*{directive}\b[^\n]*\b{name}\b", body, re.M | re.I)}


def serving_gaps(contents: str, kind: str) -> list:
    """What a private-media proxy file does not send: header names on ``/media/``, then the maintenance CSP.

    A header counts on a route when the route sends it itself or (Caddy) imports
    the ``dlux_media_headers`` snippet that sends it. Only meaningful for a
    file `classify` calls ``private``; a maintenance route the file lacks (a
    legacy maintenance page) is not reported here.
    """
    gaps = []
    if kind == "caddy":
        routes = [block for block in _caddy_media_routes(contents) if block]
        snippet = _caddy_snippet_headers(contents)
        missing = set()
        for start, end, _indent in routes:
            body = contents[start:end]
            sent = _headers_in(body, kind) | (snippet if re.search(rf"^[ \t]*import {CADDY_SNIPPET}[ \t]*$", body, re.M) else set())
            missing |= set(MEDIA_HEADERS) - sent
        maintenance = [block for block in _caddy_maintenance_routes(contents) if block]
    else:
        routes = _nginx_media_locations(contents)
        missing = set()
        for start, end, _indent in routes:
            missing |= set(MEDIA_HEADERS) - _headers_in(contents[start:end], kind)
        if "$dlux_media_csp" in contents and "map $uri $dlux_media_csp" not in contents:
            missing.add(MEDIA_CSP_HEADER)
        if "$dlux_media_disposition" in contents and "map $uri $dlux_media_disposition" not in contents:
            missing.add(DISPOSITION)
        maintenance = [block for block in _nginx_maintenance_locations(contents) if block]
    gaps.extend(name for name in MEDIA_HEADERS if name in missing)
    if any(not re.search(r"\bContent-Security-Policy\b", contents[start:end], re.I) for start, end, _ in maintenance):
        gaps.append(MAINTENANCE_GAP)
    return gaps


def _insert_before_closing_file_server(text: str, block, line: str):
    """``text`` with ``line`` added just above the block's own ``file_server`` line, or None when it has none."""
    start, end, _indent = block
    body = text[start:end]
    match = re.search(r"^([ \t]*)file_server\b", body, re.M)
    if not match:
        return None
    position = start + match.start()
    return text[:position] + f"{match.group(1)}{line}\n" + text[position:]


def _harden_caddyfile(text: str) -> str:
    if not _caddy_snippet_headers(text) >= set(MEDIA_HEADERS):
        if re.search(rf"^\({CADDY_SNIPPET}\) \{{", text, re.M):
            raise StackCleanupError(
                f"The Caddyfile's ({CADDY_SNIPPET}) snippet is not DjangoLux's; compare it with a fresh "
                "'python -m dlux startproject' by hand."
            )
        # Its first line: an address may go on after a comma, also below a comment or an empty line.
        between = r",[ \t]*(?:#[^\n]*)?\n(?:[ \t]*(?:#[^\n]*)?\n)*[ \t]*"
        site = re.search(rf"^(?!\(|\{{[ \t]*$)(?:[^\s#][^\n#]*{between})*[^\s#][^\n]*\{{[ \t]*$", text, re.M)
        if not site:
            raise StackCleanupError("The Caddyfile has no site block to place the media headers before.")
        text = text[: site.start()] + caddy_media_snippet() + "\n" + text[site.start():]
    for index in (0, 1):
        block = _caddy_media_routes(text)[index]
        if block is None:
            continue
        body = text[block[0]:block[1]]
        if re.search(rf"^[ \t]*import {CADDY_SNIPPET}[ \t]*$", body, re.M):
            continue
        if _headers_in(body, "caddy"):
            raise StackCleanupError("A Caddyfile /media/ route sets its own serving headers; add the rest by hand.")
        updated = _insert_before_closing_file_server(text, block, f"import {CADDY_SNIPPET}")
        if updated is None:
            raise StackCleanupError("A Caddyfile /media/ route has no file_server line to place the media headers before.")
        text = updated
    for index in (0, 1):
        block = _caddy_maintenance_routes(text)[index]
        if block is None or re.search(r"\bContent-Security-Policy\b", text[block[0]:block[1]], re.I):
            continue
        updated = _insert_before_closing_file_server(text, block, f'header Content-Security-Policy "{MAINTENANCE_CSP}"')
        if updated is None:
            raise StackCleanupError("A Caddyfile maintenance route has no file_server line to place its CSP before.")
        text = updated
    return text


def _close_line(text: str, block) -> int:
    """Offset of the line that closes ``block``."""
    line_break = text.rfind("\n", block[0], block[1] - 1)
    if line_break < 0:
        raise StackCleanupError("An nginx location stands on one line; put its closing brace on a line of its own first.")
    return line_break + 1


def _harden_nginx(text: str) -> str:
    if "map $uri $dlux_media_csp" not in text or "map $uri $dlux_media_disposition" not in text:
        if "map $uri $dlux_media_csp" in text or "map $uri $dlux_media_disposition" in text:
            raise StackCleanupError("The nginx template has only one of the media header maps; add the other by hand.")
        server = re.search(r"^server[ \t]*\{[ \t]*$", text, re.M)
        if not server:
            raise StackCleanupError("The nginx template has no server block to place the media header maps before.")
        text = text[: server.start()] + nginx_media_maps() + "\n" + text[server.start():]
    start = 0
    pattern = re.compile(r"^[ \t]*location (?:\^~ )?/media/(?!dlux_backups/)\S* \{", re.M)
    while (block := _block(text, pattern, start)) is not None:
        body = text[block[0]:block[1]]
        present = _headers_in(body, "nginx")
        if present >= set(MEDIA_HEADERS) or _nginx_only_refuses(body):
            start = block[1]
            continue
        if present:
            raise StackCleanupError("An nginx /media/ location sets some serving headers itself; add the rest by hand.")
        indent = block[2]
        one_line = re.fullmatch(r"([ \t]*location [^\n{]*)\{[ \t]*root /app;[ \t]*\}[ \t]*\n", body)
        lines = "".join(f"{indent}{line}\n" for line in _NGINX_HEADER_LINES)
        if one_line:
            replacement = f"{one_line.group(1).rstrip()} {{\n{indent}    root /app;\n{lines}{indent}}}\n"
            text = text[:block[0]] + replacement + text[block[1]:]
            start = block[0] + len(replacement)
        else:
            close = _close_line(text, block)
            text = text[:close] + lines + text[close:]
            start = block[1] + len(lines)
    for index, suffix in ((0, " always"), (1, "")):
        block = _nginx_maintenance_locations(text)[index]
        if block is None or re.search(r"\bContent-Security-Policy\b", text[block[0]:block[1]], re.I):
            continue
        close = _close_line(text, block)
        text = text[:close] + f'{block[2]}    add_header Content-Security-Policy "{MAINTENANCE_CSP}"{suffix};\n' + text[close:]
    return text


def harden(contents: str, kind: str) -> str:
    """``contents`` with the serving headers ``serving_gaps`` reports added; unchanged when none are missing."""
    if not serving_gaps(contents, kind):
        return contents
    return _harden_caddyfile(contents) if kind == "caddy" else _harden_nginx(contents)


def _hardenable(contents: str, kind: str) -> bool:
    try:
        harden(contents, kind)
    except StackCleanupError:
        return False
    return True
