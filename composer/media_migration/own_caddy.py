"""The ``file_server`` lines of a Caddyfile that hand out stored files, and the headers each one sends."""

from __future__ import annotations

from typing import Iterable, List, Mapping, NamedTuple, Optional, Sequence, Set, Tuple

from ..proxy_syntax import _join, _literal, Directive
from .generated_routes import MEDIA_FOLDER, MEDIA_HEADERS
from .own_rules import asks, Blocks, by_block, endings, is_media, is_one_picture, missing, OwnRoute, protects


def _limits(words: Sequence[str], scopes: Sequence[int], inside: Blocks) -> Tuple[bool, Optional[List[str]]]:
    """``(conditional, paths)`` of a directive's matcher; ``paths`` is None when no path limits it."""
    name = next((word for word in words[1:2] if word.startswith(("/", "@"))), "")
    if name.startswith("/"):
        return True, [name]
    for scope in reversed(scopes) if name else ():
        for entry in inside.get(scope, ()):
            if entry.words[:1] == (name,):
                parts = [inner.words for inner in inside.get(entry.opens, ())] if entry.opens else [entry.words[1:]]
                return True, next((list(part[1:]) for part in parts if part[:1] == ("path",)), None)
    return bool(name), None


def _header_fields(entry: Directive, inside: Blocks) -> List[Tuple[str, str]]:
    """``(field, value)`` of a ``header`` line or block, the field with its sign."""
    if entry.opens:
        lines = [inner.words for inner in inside.get(entry.opens, ())]
    else:
        words = entry.words[1:]
        lines = [words[1:] if words and (words[0] == "*" or words[0].startswith(("/", "@"))) else words]
    # Caddy drops a colon after the name, in a block only.
    return [((words[0][:-1] if entry.opens and words[0].endswith(":") else words[0]).lower(), " ".join(words[1:])) for words in lines if words]


class _Way(NamedTuple):
    """One address the route answers. Taking a prefix off starts a new address, so there is one start for each."""

    starts: Tuple[str, ...] = ("/",)
    last: str = ""

    def narrowed(self, limit: str) -> "_Way":
        return _Way((*self.starts[:-1], _literal(limit) or self.starts[-1]), limit)

    def at(self, start: str) -> "_Way":
        return self._replace(starts=(*self.starts[:-1], start))


class _CaddyRoute(NamedTuple):
    """One ``file_server`` and what stands around it."""

    entry: Directive
    order: Mapping[int, int]
    inside: Blocks

    def before(self, line: Directive, other: Directive) -> bool:
        return self.order[id(line)] < self.order[id(other)]

    def is_route(self, depth: int) -> bool:
        """``route`` keeps the written order; every other block is sorted by Caddy."""
        return self.entry.blocks[depth][:1] == ("route",)

    def around(self) -> List[Directive]:
        """The directives of the blocks around it; those of the site only when it stands in the site itself."""
        scopes = self.entry.parents[1:] or self.entry.parents
        found = [directive for scope in scopes for directive in self.inside.get(scope, ())]
        return found + [inner for directive in found if directive.words[:1] == ("forward_auth",)
                        for inner in self.inside.get(directive.opens, ())]

    def roots(self) -> List[Directive]:
        """The ``root`` lines that count for it: those of the nearest block that has any."""
        for scope in (self.entry.opens, *reversed(self.entry.parents)):
            found = [line for line in self.inside.get(scope, ()) if scope and line.words[:1] == ("root",) and len(line.words) > 1]
            if found:
                return found
        return []

    def strips(self, depth: int) -> Optional[Directive]:
        """The line of this block that takes a prefix off the address."""
        lines = self.inside.get(self.entry.parents[depth], ()) if depth else ()
        return next((line for line in lines if line.words[:2] == ("uri", "strip_prefix")), None)

    def ways(self) -> Tuple[List[_Way], List[int]]:
        """The addresses it answers, and for each block which of a way's starts its lines see."""
        ways, sees = [_Way()], [0]
        for depth, words in enumerate((*self.entry.blocks, self.entry.words)):
            if not depth:
                continue
            _conditional, limits = _limits(words, self.entry.parents[:depth], self.inside)
            ways = [way.narrowed(limit) for way in ways for limit in limits] if limits else ways
            if words[:1] == ("handle_path",):
                ways = [way._replace(starts=(*way.starts, "/")) for way in ways]
            sees.append(len(ways[0].starts) - 1)
            if depth < len(self.entry.parents) and self.strips(depth):
                ways = [way._replace(starts=(*way.starts, "/")) for way in ways]
        return ways, sees

    def media_ways(self, ways: List[_Way]) -> List[_Way]:
        """Those under which it hands out stored files."""
        found = []
        for line in self.roots():
            for way in ways:
                root = line.words[-1]
                if len(line.words) > 2 and line.words[1].startswith("/") and len(way.starts) == 1:
                    way = way.narrowed(line.words[1])
                place = _join(root, way.starts[-1])
                if not is_media(root) or not is_media(place):
                    continue
                if MEDIA_FOLDER.startswith(place.rstrip("/") + "/"):
                    way = way.at(way.starts[-1].rstrip("/") + MEDIA_FOLDER[len(place.rstrip("/")):] + "/")
                found.append(way)
        # The volume can be mounted under another name, or the address changed on the way.
        return found or (ways if asks(self.around()) else [])

    def sent(self, way: _Way, sees: Sequence[int]) -> Set[str]:
        """The headers, in small letters, that this address can get."""
        lines = []
        for depth, scope in enumerate(self.entry.parents):
            strip = self.strips(depth)
            for line in self.inside.get(scope, ()):
                if line.words[:1] != ("header",) or self.is_route(depth) and self.before(self.entry, line):
                    continue
                late = strip is not None and self.is_route(depth) and self.before(strip, line)
                start = way.starts[sees[depth] + late].rstrip("/") + "/"
                conditional, limits = _limits(line.words, self.entry.parents, self.inside)
                if limits is not None and not any(start.startswith(_literal(limit)) for limit in limits):
                    continue
                always = not conditional or any(limit == _literal(limit) + "*" for limit in limits or ())
                # Caddy sorts the lines with no condition last, so they win; one taken off or marked ">" waits longer.
                for field, value in _header_fields(line, self.inside):
                    lines.append(((field[0] in "->", depth, always and not self.is_route(depth)), field, value, always))
        sent: Set[str] = set()
        for _place, field, value, always in sorted(lines, key=lambda line: line[0]):
            name = field.lstrip("-+?>")
            if not field.startswith("-") and protects(name, value):
                sent.add(name)
            elif always and field[0] not in "+?":
                # Taken off, or overwritten; under a condition it is still sent on the rest.
                sent.discard(name)
        return sent

    def passed_on(self) -> Set[str]:
        """The headers of the app's own answer, where the proxy only sends the file it named."""
        names = {name.lower() for name in MEDIA_HEADERS}
        for line in self.around():
            if line.words[:1] == ("copy_response_headers",):
                lists = {"include": set(), "exclude": set()}
                for inner in self.inside.get(line.opens, ()) if line.opens else ():
                    lists.setdefault(inner.words[0], set()).update(word.lower() for word in inner.words[1:])
                return (names & lists["include"] if lists["include"] else names) - lists["exclude"]
        return set()


def caddy_routes(entries: List[Directive]) -> Iterable[OwnRoute]:
    inside, order = by_block(entries), {id(entry): index for index, entry in enumerate(entries)}
    for entry in entries:
        if entry.words[:1] != ("file_server",) or not entry.parents:
            continue
        if any(words[:1] in (("handle_errors",), ("intercept",)) for words in entry.blocks):
            continue
        route = _CaddyRoute(entry, order, inside)
        ways, sees = route.ways()
        found = [way for way in route.media_ways(ways) if not is_one_picture(way.last)]
        if found:
            lacks = {name for way in found for name in missing(route.sent(way, sees) | route.passed_on(), endings(way.last))}
            yield OwnRoute(" ".join(entry.blocks[0]) or "the global block", entry.line, [name for name in MEDIA_HEADERS if name in lacks])
