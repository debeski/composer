"""Who may fetch a stored file: sorts one proxy file into legacy, private or custom, names every other open route to the media folder, and replaces the generated public block with the private routes."""

from __future__ import annotations

import re

from .. import proxy_syntax
from ..stack_cleanup import StackCleanupError
from .generated_routes import ACCESS_URI, caddy_media_blocks, MEDIA_FOLDER, nginx_media_blocks, PUBLIC_MEDIA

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


#: One part of the folder, by its name: ``/media/receipts/*``. In Caddy ``/media/`` alone is that one address.
_CADDY_PART = re.compile(r"/media/?|/media/[A-Za-z0-9_.-][^*?{\\]*\*?")
_NGINX_PART = re.compile(r"/media/[A-Za-z0-9_./-]+")


def _harmless(word: str, kind: str) -> bool:
    """Does refusing ``word`` keep its meaning beside the generated routes, and leave the rest of ``/media/`` served?

    In nginx the longest prefix wins, so a refusal above or on a public folder would lose to
    the location the repair adds for that folder, and a pattern loses to any ``^~`` one.
    """
    if kind == "caddy":
        return bool(_CADDY_PART.fullmatch(word))
    public = [f"/media/{prefix}" for prefix in PUBLIC_MEDIA]
    return bool(_NGINX_PART.fullmatch(word)) and not any(folder.startswith(word) for folder in public)


def _refusals(contents: str, kind: str):
    """``(harmless lines, others)``: the lines of directives that only close named parts of ``/media/`` (a refusal, a
    block of nothing else, a matcher used by those alone), and whether another refusal there may close more."""
    read = proxy_syntax.caddy(contents) if kind == "caddy" else proxy_syntax.nginx(contents)
    if read is None:
        return set(), True
    inside: dict = {}
    for entry in read:
        inside.setdefault(entry.parents[-1] if entry.parents else 0, []).append(entry)
    owners = {entry.opens: entry for entry in read if entry.opens}
    matchers: dict = {}
    for entry in read:
        if entry.words and entry.words[0].startswith("@"):
            around = [word for inner in inside.get(entry.opens, ()) for word in inner.words] if entry.opens else []
            matchers.setdefault(entry.words[0], []).extend([*entry.words[1:], *around])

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

    harmless, others = set(), False
    for entry in read:
        named = [word for word in entry.words if "/media" in word]
        if not named:
            # `respond 404` in a block, or `respond @name 404`: what is closed is named around it.
            if entry.words and _refuses(entry, kind):
                around = [word for block in entry.blocks for word in block]
                around += [word for name in (*entry.words[1:], *around) for word in matchers.get(name, ())]
                others = others or any("/media" in word and not _harmless(word, kind) for word in around)
            continue
        owner = owners.get(entry.parents[-1]) if entry.parents else None
        matcher = owner if owner is not None and owner.words and owner.words[0].startswith("@") else entry
        if not closes(matcher):
            continue
        plain = kind == "caddy" or len(entry.words) < 3 or entry.words[1] in ("^~", "=")
        if plain and all(_harmless(word, kind) for word in named):
            harmless.add(entry.line)
        else:
            others = True
    return harmless, others


def may_be_closed(contents: str, kind: str) -> bool:
    """Is there a refusal that may close all of ``/media/``, or more than one named part? Then a person has to judge."""
    return _refusals(contents, kind)[1]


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

    ``legacy`` is the generated block, alone or beside rules that only refuse a
    part of the folder by its name: those stay as they are. A file with ``/media/`` rules of its own that
    hand something out is ``custom``: rewriting it could break what it serves,
    so it is reported, never rewritten.
    """
    if _asks_the_app(contents, kind):
        return PRIVATE
    pattern = _CADDY_LEGACY if kind == "caddy" else _NGINX_LEGACY
    match = pattern.search(contents)
    if match:
        rest = contents[: match.start()] + contents[match.end():]
        harmless, others = _refusals(rest, kind)
        if not others and not set(_media_rules(rest)) - harmless:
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
