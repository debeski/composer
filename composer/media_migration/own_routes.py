"""The routes a project wrote itself to hand out stored files, and which of the generated routes' headers each one sends."""

from __future__ import annotations

from typing import Iterable, List, Mapping, Optional, Sequence, Set

from .. import proxy_syntax
from ..proxy_syntax import _expanded, _join, _literal, Directive
from .generated_routes import DISPOSITION, MEDIA_HEADERS
from .own_caddy import caddy_routes
from .own_rules import asks, by_block, endings, is_media, is_one_picture, missing, OwnRoute, protects
from .proxy_blocks import _caddy_media_routes, _nginx_media_locations
from .serving_headers import serving_gaps


def _generated_lines(contents: str, kind: str) -> Set[int]:
    """The lines of the generated ``/media/`` routes."""
    blocks = _caddy_media_routes(contents) if kind == "caddy" else _nginx_media_locations(contents)
    lines: Set[int] = set()
    for start, end, _indent in filter(None, blocks):
        first = contents.count("\n", 0, start)
        lines.update(range(first, first + contents.count("\n", start, end) + 1))
    return lines


def _nginx_routes(entries: List[Directive]) -> Iterable[OwnRoute]:
    inside = by_block(entries)
    checks = {
        entry.words[-1] for entry in entries
        if entry.words[:1] == ("location",) and entry.opens and asks(inside.get(entry.opens, ()))
    }
    for entry in entries:
        if entry.words[:1] != ("location",) or not entry.opens or len(entry.words) < 2:
            continue
        own = inside.get(entry.opens, [])
        names = {line.words[0] for line in own if line.words}
        if names & {"return", "proxy_pass", "fastcgi_pass", "uwsgi_pass"}:
            continue
        if ("deny", "all") in {line.words for line in own} and "allow" not in names:
            continue
        # From the location outwards; nginx takes these from the nearest level that has any.
        scopes = [entry.opens, *reversed(entry.parents), 0]

        def nearest(*directives: str) -> List[Directive]:
            return next((found for found in ([line for line in inside.get(scope, ()) if line.words[:1] and line.words[0] in directives]
                                             for scope in scopes) if found), [])

        folder = nearest("alias", "root")
        alias = folder[-1].words[-1] if folder and folder[-1].words[0] == "alias" else ""
        root = folder[-1].words[-1] if folder and not alias else ""
        place = _literal(alias) if alias else _join(_literal(root), _literal(entry.words[-1].lstrip("^"))) if root else ""
        if not is_media(place) and not any(line.words[-1] in checks for line in nearest("auth_request")):
            continue
        if not alias and not root:
            continue
        sent = {line.words[1].lower() for line in nearest("add_header")
                if len(line.words) > 1 and protects(line.words[1].lower(), " ".join(line.words[2:]))}
        if "internal" in names:
            # The app answers and nginx sends the file. Of the app's headers it keeps only this one.
            sent.add(DISPOSITION.lower())
        pattern = entry.words[-1]
        if entry.words[1] == "=" and is_one_picture(pattern):
            continue
        # The start of an address is no file name: only a whole address or a pattern says how the file ends.
        ends = endings(pattern) if entry.words[1] in ("=", "~", "~*") else set()
        yield OwnRoute(" ".join(entry.words), entry.line, missing(sent, ends))


def own_routes(
    contents: str, kind: str, snippets: Optional[Mapping[str, Sequence[Directive]]] = None, *, site: bool = False,
) -> List[OwnRoute]:
    """Each route that hands out stored files without every header of the generated ones, by its line from 1.

    Only for a file that asks the app (`classify`: ``private``), or a ``site`` file beside it. The generated routes
    are left to `serving_gaps` where it reports them. A header set under a condition counts, as in the generated
    files; one that an ``import`` or ``include`` of another file brings does not, because it cannot be seen here.
    """
    read = proxy_syntax.caddy(contents) if kind == "caddy" else proxy_syntax.nginx(contents)
    generated = set() if site else _generated_lines(contents, kind)
    routes: List[OwnRoute] = []
    if read is not None and kind == "caddy":
        here = proxy_syntax.caddy_snippets(contents) if snippets is None else snippets
        routes = list(caddy_routes(_expanded(read, here, own_lines=snippets is None)))
    elif read is not None:
        routes = list(_nginx_routes(read))
    if not (site or generated or routes):
        return [OwnRoute("", 0, list(MEDIA_HEADERS))]
    named = generated if generated and set(serving_gaps(contents, kind)) & set(MEDIA_HEADERS) else set()
    return [route._replace(line=route.line + 1) for route in routes if route.missing and route.line not in named]
