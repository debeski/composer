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
_ERROR_STATUS = re.compile(r"[45]\d\d")
_CLOSING_BLOCKS = ("handle", "handle_path", "route", "location")
#: Lines beside a refusal that change nothing about who gets the file.
_SILENT = ("access_log", "log_not_found", "error_log")
_CADDY_UPSTREAM = re.compile(r"^[ \t]*reverse_proxy[ \t]+(\S+)[ \t]*$", re.M)


def _media_rules(contents: str) -> dict:
    """``{number: line}`` of the non-comment lines naming a ``/media/`` path other than the backups block."""
    return {
        number: line for number, line in enumerate(contents.splitlines())
        if "/media/" in line and not line.lstrip().startswith("#") and "/media/dlux_backups/" not in line
    }


def _refuses(entry, kind: str) -> bool:
    """Does this directive on its own answer with an error, whoever asks?"""
    name, last = entry.words[0], entry.words[-1]
    if kind == "caddy":
        return name == "abort" or (name in ("respond", "error") and bool(_ERROR_STATUS.fullmatch(last)))
    return (name == "return" and bool(_ERROR_STATUS.fullmatch(entry.words[1] if len(entry.words) > 1 else ""))) \
        or entry.words == ("deny", "all")


def _refusing_lines(contents: str, kind: str) -> set:
    """The lines of directives that only close a part of ``/media/``: a refusal, a block of nothing else, or a matcher
    used by those alone. A refusal of the whole folder is not one: such a file no longer serves it."""
    read = proxy_syntax.caddy(contents) if kind == "caddy" else proxy_syntax.nginx(contents)
    if read is None:
        return set()
    inside: dict = {}
    for entry in read:
        inside.setdefault(entry.parents[-1] if entry.parents else 0, []).append(entry)

    def closes(entry) -> bool:
        if not entry.words:
            return False
        if entry.words[0].startswith("@"):
            uses = [other for other in read if entry.words[0] in other.words[1:]]
            return bool(uses) and all(closes(use) for use in uses)
        if _refuses(entry, kind):
            return True
        own = inside.get(entry.opens, ()) if entry.opens else ()
        real = [child for child in own if child.words and child.words[0] not in _SILENT]
        return entry.words[0] in _CLOSING_BLOCKS and bool(real) and all(_refuses(child, kind) for child in real)

    found = set()
    for entry in read:
        owner = next((other for other in read if entry.parents and other.opens == entry.parents[-1]), None)
        # `@name { path /media/x/* }` is one matcher over several lines.
        if any(_whole_folder(word) for word in entry.words):
            continue
        if closes(owner if owner is not None and owner.words and owner.words[0].startswith("@") else entry):
            found.add(entry.line)
    return found


def _whole_folder(word: str) -> bool:
    return word.rstrip("*").rstrip("/") == "/media"


def _closed_above(contents: str, line: int) -> bool:
    """Does a refusal of the whole ``/media/`` folder stand before ``line`` in the same ordered ``route`` block?"""
    read = proxy_syntax.caddy(contents) or ()
    below = next((entry for entry in read if entry.line == line), None)
    return below is not None and any(
        entry.line < line and entry.parents and entry.parents[-1] in below.parents and entry.blocks[-1][:1] == ("route",)
        and _refuses(entry, "caddy") and len(entry.words) > 1 and _whole_folder(entry.words[1])
        for entry in read if entry.words
    )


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
    return [(where, line + 1) for where, line in found or () if kind != "caddy" or not _closed_above(contents, line)]


def classify(contents: str, kind: str) -> str:
    """``legacy``, ``private``, ``custom`` or ``""`` (no ``/media/`` route at all).

    ``legacy`` is the generated block, alone or beside rules that only refuse a
    path: those stay as they are. A file with ``/media/`` rules of its own that
    hand something out is ``custom``: rewriting it could break what it serves,
    so it is reported, never rewritten.
    """
    if _asks_the_app(contents, kind):
        return PRIVATE
    pattern = _CADDY_LEGACY if kind == "caddy" else _NGINX_LEGACY
    match = pattern.search(contents)
    if match:
        rest = contents[: match.start()] + contents[match.end():]
        if not set(_media_rules(rest)) - _refusing_lines(rest, kind):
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
