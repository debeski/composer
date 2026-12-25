"""Who may fetch a stored file: sorts one proxy file into legacy, private or custom, names every other open route to the media folder, and replaces the generated public block with the private routes."""

from __future__ import annotations

import re

from .. import proxy_syntax
from ..stack_cleanup import StackCleanupError
from .generated_routes import ACCESS_URI, caddy_media_blocks, MEDIA_FOLDER, nginx_media_blocks

LEGACY, PRIVATE, CUSTOM = "legacy", "private", "custom"

_CADDY_LEGACY = re.compile(
    r"^([ \t]*)(?:# Media files\.[^\n]*\n\1)?handle_path /media/\* \{\n"
    r"[ \t]*root \* /app/media\n[ \t]*file_server\n\1\}\n",
    re.M,
)
_NGINX_LEGACY = re.compile(r"^([ \t]*)location /media/ \{\n[ \t]*alias /app/media/;\n\1\}\n", re.M)
_CADDY_UPSTREAM = re.compile(r"^[ \t]*reverse_proxy[ \t]+(\S+)[ \t]*$", re.M)


def _media_rules(contents: str) -> list:
    """Non-comment lines naming a ``/media/`` path other than the backups block."""
    return [
        line for line in contents.splitlines()
        if "/media/" in line and not line.lstrip().startswith("#") and "/media/dlux_backups/" not in line
    ]


def _asks_the_app(contents: str, kind: str) -> bool:
    """Does a directive, not a comment, name the access check?"""
    read = proxy_syntax.caddy(contents) if kind == "caddy" else proxy_syntax.nginx(contents)
    if read is None:
        return any(ACCESS_URI in line for line in contents.splitlines() if not line.lstrip().startswith("#"))
    return any(ACCESS_URI in word for entry in read for word in entry.words)


def open_routes(contents: str, kind: str, snippets=None) -> list:
    """``(where, line)`` of each route that hands the whole media folder to anyone, the generated block excepted."""
    match = (_CADDY_LEGACY if kind == "caddy" else _NGINX_LEGACY).search(contents)
    if match and classify(contents, kind) == LEGACY:
        contents = contents[: match.start()] + "\n" * match.group(0).count("\n") + contents[match.end():]
    if kind == "caddy":
        found = proxy_syntax.caddy_open_routes(contents, MEDIA_FOLDER, snippets)
    else:
        found = proxy_syntax.nginx_open_routes(contents, MEDIA_FOLDER)
    return [(where, line + 1) for where, line in found or ()]


def classify(contents: str, kind: str) -> str:
    """``legacy``, ``private``, ``custom`` or ``""`` (no ``/media/`` route at all).

    ``legacy`` is only the generated block on its own. A file that adds its own
    ``/media/`` rules (a project that already refuses its private folders, or
    keeps uploads public on purpose) is ``custom``: rewriting it could break
    what it serves, so it is reported, never rewritten.
    """
    if _asks_the_app(contents, kind):
        return PRIVATE
    pattern = _CADDY_LEGACY if kind == "caddy" else _NGINX_LEGACY
    match = pattern.search(contents)
    if match and not _media_rules(contents[: match.start()] + contents[match.end():]):
        return LEGACY
    return CUSTOM if _media_rules(contents) else ""


def migrate_caddyfile(contents: str) -> str:
    match = _CADDY_LEGACY.search(contents)
    if not match:
        raise StackCleanupError("The Caddyfile has no generated `handle_path /media/*` block to replace.")
    upstreams = list(dict.fromkeys(_CADDY_UPSTREAM.findall(contents)))
    app = [upstream for upstream in upstreams if re.fullmatch(r"(?:http://)?web(?::\d+)?", upstream)]
    if not app and len(upstreams) > 1:
        raise StackCleanupError(
            "The Caddyfile leads to more than one service and none is `web`; add the private /media/ route by hand."
        )
    upstream = (app or upstreams or ["web:8000"])[0]
    return contents[: match.start()] + caddy_media_blocks(match.group(1), upstream) + contents[match.end():]


def migrate_nginx(contents: str) -> str:
    match = _NGINX_LEGACY.search(contents)
    if not match:
        raise StackCleanupError("The nginx template has no generated `location /media/` block to replace.")
    if "$forwarded_proto" not in contents:
        raise StackCleanupError(
            "The nginx template predates `$forwarded_proto`; apply DjangoLux's stack schema 4 "
            "nginx template by hand."
        )
    upstream = "$web_upstream" if "set $web_upstream" in contents else "web:8000"
    return contents[: match.start()] + nginx_media_blocks(match.group(1), upstream) + contents[match.end():]
