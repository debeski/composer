"""Read a Caddyfile or an nginx file as directives in blocks, not as lines of text.

A comment, a quoted text and a brace after a comment mean nothing to the proxy, and
a second site or a snippet is not the app's site; a line pattern sees none of that.
Only what the callers need is read: the words of each directive, the blocks around
it and its line. A file that cannot be read this way gives None, and nothing is then
concluded from it or changed in it.
"""

from __future__ import annotations

import posixpath
import re
from typing import Dict, List, Mapping, NamedTuple, Optional, Sequence, Tuple

Words = Tuple[str, ...]


class Directive(NamedTuple):
    words: Words
    #: The words that open each block around it, outermost first; ``()`` for a bare ``{``.
    blocks: Tuple[Words, ...]
    #: Which block it is in, among all: two blocks can open with the same words.
    parents: Tuple[int, ...]
    #: The number of the block it opens, or 0.
    opens: int
    #: Its first line, from 0.
    line: int


def _caddy_tokens(text: str) -> Optional[List[Tuple[str, int]]]:
    """``(word, line)``; a line's end is ``("\\n", line)``. None when a quote is not closed."""
    tokens: List[Tuple[str, int]] = []
    position, line, size = 0, 0, len(text)
    while position < size:
        char = text[position]
        if char == "\n":
            tokens.append(("\n", line))
            line, position = line + 1, position + 1
        elif char == "\\" and text[position + 1:position + 2] == "\n":
            line, position = line + 1, position + 2
        elif char.isspace():
            position += 1
        elif char == "#":
            end = text.find("\n", position)
            position = size if end < 0 else end
        elif char in "\"`":
            end = position + 1
            while end < size and text[end] != char:
                end += 2 if char == '"' and text[end] == "\\" else 1
            if end >= size:
                return None
            tokens.append((text[position + 1:end], line))
            line += text.count("\n", position, end)
            position = end + 1
        else:
            end = position
            while end < size and not text[end].isspace():
                end += 1
            word = text[position:end]
            heredoc = re.fullmatch(r"<<([A-Za-z0-9_-]+)", word)
            if heredoc:
                close = re.compile(rf"^[ \t]*{re.escape(heredoc.group(1))}(?=\s|$)", re.M).search(text, end)
                if close is None:
                    return None
                tokens.append((text[end:close.start()], line))
                line += text.count("\n", position, close.end())
                position = close.end()
                continue
            tokens.append((word, line))
            position = end
    return tokens + [("\n", line)]


def caddy(text: str) -> Optional[List[Directive]]:
    tokens = _caddy_tokens(text.lstrip("\ufeff"))
    if tokens is None:
        return None
    found: List[Directive] = []
    blocks: List[Words] = []
    parents: List[int] = []
    count, words, start = 0, [], 0
    for word, line in tokens:
        if word != "\n":
            start = line if not words else start
            words.append(word)
            continue
        if not words or (words[-1].endswith(",") and not blocks):
            continue
        if words == ["}"]:
            if not blocks:
                return None
            blocks.pop()
            parents.pop()
        elif words[-1] == "{":
            count += 1
            opening = tuple(words[:-1])
            found.append(Directive(opening, tuple(blocks), tuple(parents), count, start))
            blocks.append(opening)
            parents.append(count)
        else:
            found.append(Directive(tuple(words), tuple(blocks), tuple(parents), 0, start))
        words = []
    return None if blocks or words else found


def nginx(text: str) -> Optional[List[Directive]]:
    text = text.lstrip("\ufeff")
    found: List[Directive] = []
    blocks: List[Words] = []
    parents: List[int] = []
    count, position, line, size = 0, 0, 0, len(text)
    words: List[str] = []
    start = 0
    while position < size:
        char = text[position]
        if char == "\n":
            line, position = line + 1, position + 1
        elif char.isspace():
            position += 1
        elif char == "#":
            end = text.find("\n", position)
            position = size if end < 0 else end
        elif char == ";":
            if words:
                found.append(Directive(tuple(words), tuple(blocks), tuple(parents), 0, start))
            words, position = [], position + 1
        elif char == "{":
            count += 1
            found.append(Directive(tuple(words), tuple(blocks), tuple(parents), count, start))
            blocks.append(tuple(words))
            parents.append(count)
            words, position = [], position + 1
        elif char == "}":
            if not blocks or words:
                return None
            blocks.pop()
            parents.pop()
            position += 1
        else:
            start = line if not words else start
            if char in "\"'":
                end = position + 1
                while end < size and text[end] != char:
                    end += 2 if text[end] == "\\" else 1
                if end >= size:
                    return None
                words.append(text[position + 1:end])
                line += text.count("\n", position, end)
                position = end + 1
                continue
            end = position
            while end < size and not text[end].isspace() and text[end] not in ";{}":
                # ${NAME}: a variable, or what the image's envsubst fills in.
                close = text.find("}", end) if text.startswith("${", end) else -1
                end = close + 1 if close > 0 else end + 1
            words.append(text[position:end])
            position = end
    return None if blocks or words else found


# --- Who can read a folder -----------------------------------------------------

#: Directives that let a request through only for who may see it, or not for everyone.
_CADDY_GUARDS = ("forward_auth", "basic_auth", "basicauth", "authorize")
_CADDY_OPEN_MATCHERS = ("path", "path_regexp", "method", "file", "host", "protocol")
_NGINX_GUARDS = ("auth_request", "auth_basic", "internal", "allow", "deny")


def _join(root: str, path: str) -> str:
    return posixpath.normpath(f"{root}/{path}")


def _holds(served: str, folder: str) -> bool:
    """Is ``folder``, or what holds it, what ``served`` hands out?"""
    served = posixpath.normpath(served or "/")
    return served == folder or served == "/" or folder.startswith(served + "/")


def _literal(pattern: str) -> str:
    """The fixed start of a path pattern: ``/media/public/`` of ``/media/public/*.png``."""
    return re.split(r"[*?{\[(\\^$|]", pattern, maxsplit=1)[0]


def caddy_snippets(*texts: str) -> Dict[str, List[Directive]]:
    """``{name: directives}`` of the ``(name)`` snippets the files define."""
    snippets: Dict[str, List[Directive]] = {}
    for text in texts:
        for entry in caddy(text) or ():
            name = entry.blocks[0][0] if entry.blocks and entry.blocks[0] else ""
            if name.startswith("(") and name.endswith(")"):
                snippets.setdefault(name[1:-1], []).append(entry)
    return snippets


def _expanded(
    directives: Sequence[Directive], snippets: Mapping[str, Sequence[Directive]], *, own_lines: bool = False,
) -> List[Directive]:
    """``directives`` with each ``import`` of a snippet replaced by the snippet, and the snippets left out.

    What a snippet brings has the line of the ``import``, or with ``own_lines`` its own: for snippets of the same file.
    """
    result: List[Directive] = []
    blocks = 0

    def add(entry: Directive, outer: Directive, base: int, depth: int) -> None:
        nonlocal blocks
        if depth > 8:
            return
        moved = Directive(
            entry.words, outer.blocks + entry.blocks[1:],
            outer.parents + tuple(base + number for number in entry.parents[1:]),
            base + entry.opens if entry.opens else 0, entry.line if own_lines else outer.line)
        place(moved, depth)

    def place(entry: Directive, depth: int) -> None:
        nonlocal blocks
        if entry.words[:1] == ("import",) and len(entry.words) > 1 and entry.words[1] in snippets:
            blocks += 10000
            base = blocks  # an import inside this snippet raises the counter again
            for inner in snippets[entry.words[1]]:
                add(inner, entry, base, depth + 1)
            return
        result.append(entry)

    for entry in directives:
        outermost = entry.blocks[0] if entry.blocks else entry.words
        if outermost and outermost[0].startswith("(") and outermost[0].endswith(")"):
            continue
        place(entry, 0)
    return result


def caddy_open_routes(
    text: str, folder: str, snippets: Optional[Mapping[str, Sequence[Directive]]] = None,
) -> Optional[List[Tuple[str, int]]]:
    """``(site, line)`` of each ``file_server`` that hands the whole ``folder`` to everyone, or None when unreadable.

    A route limited to a named subfolder is the project's choice and is not listed,
    nor one behind an access check, a client address or another condition.
    """
    read = caddy(text)
    if read is None:
        return None
    entries = _expanded(read, caddy_snippets(text) if snippets is None else snippets)
    inside: Dict[int, List[Directive]] = {}
    for entry in entries:
        inside.setdefault(entry.parents[-1] if entry.parents else 0, []).append(entry)

    def matcher(name: str, scopes: Sequence[int]) -> Optional[Tuple[str, ...]]:
        """The path patterns of a matcher; None when it lets only some visitors in."""
        if not name.startswith("@"):
            return (name,)
        for scope in reversed(scopes):
            for entry in inside.get(scope, ()):
                if entry.words[:1] != (name,):
                    continue
                parts = [inner.words for inner in inside.get(entry.opens, ())] if entry.opens else [entry.words[1:]]
                if any(not part or part[0] not in _CADDY_OPEN_MATCHERS for part in parts):
                    return None
                paths = [part[1:] for part in parts if part[0] == "path"]
                return tuple(paths[0]) if paths else ("*",)
        return None

    found: List[Tuple[str, int]] = []
    for entry in entries:
        if entry.words[:1] != ("file_server",) or not entry.parents:
            continue
        scopes = entry.parents
        siblings = [directive for scope in scopes for directive in inside.get(scope, ())]
        if any(directive.words[:1] and directive.words[0] in _CADDY_GUARDS for directive in siblings):
            continue
        if any(block[:1] in (("handle_response",), ("handle_errors",)) for block in entry.blocks):
            continue
        root = next((inner.words[-1] for inner in inside.get(entry.opens, ()) if inner.words[:1] == ("root",)), "") \
            if entry.opens else ""
        for scope in reversed(scopes):
            if root:
                break
            root = next((d.words[-1] for d in inside.get(scope, ()) if d.words[:1] == ("root",) and len(d.words) > 1), "")
        if not root or not _holds(root, folder):
            continue
        strips = [d.words[2] for scope in scopes[1:] for d in inside.get(scope, ())
                  if d.words[:2] == ("uri", "strip_prefix") and len(d.words) == 3]
        limited = False
        for depth, words in list(enumerate((*entry.blocks, entry.words)))[1:]:
            names = [word for word in words[1:] if word.startswith(("/", "@", "*"))]
            if words[:1] == ("handle_path",) or not names:
                # What handle_path matched is stripped: the whole folder is behind it.
                continue
            patterns = matcher(names[0], scopes[:depth])
            if patterns is None:
                limited = True
                break
            served = []
            for pattern in patterns:
                literal = _literal(pattern)
                for strip in strips:
                    literal = literal[len(strip):] if literal.startswith(strip) else literal
                served.append(_join(root, literal[:literal.rfind("/") + 1] if literal != pattern else literal))
            if not any(_holds(place, folder) for place in served):
                limited = True
                break
        if not limited:
            found.append((" ".join(entry.blocks[0]) or "the global block", entry.line))
    return found


def nginx_open_routes(text: str, folder: str) -> Optional[List[Tuple[str, int]]]:
    """``(location, line)`` of each nginx location that hands the whole ``folder`` to everyone, or None when unreadable."""
    entries = nginx(text)
    if entries is None:
        return None
    inside: Dict[int, List[Directive]] = {}
    for entry in entries:
        inside.setdefault(entry.parents[-1] if entry.parents else 0, []).append(entry)
    found: List[Tuple[str, int]] = []
    for entry in entries:
        if entry.words[:1] != ("location",) or not entry.opens or len(entry.words) < 2:
            continue
        own = inside.get(entry.opens, [])
        names = {directive.words[0] for directive in own if directive.words}
        if names & {"return", "proxy_pass", "fastcgi_pass", "uwsgi_pass"} or entry.words[1] == "=":
            continue
        scopes = (0, *entry.parents, entry.opens)
        around = [directive for scope in scopes for directive in inside.get(scope, ())]
        if any(directive.words[:1] and directive.words[0] in _NGINX_GUARDS and directive.words[-1:] != ("off",)
               and directive.words != ("allow", "all") for directive in around):
            continue
        location = _literal(entry.words[-1].lstrip("^"))
        alias = next((directive.words[-1] for directive in own if directive.words[0] == "alias"), "")
        if alias:
            served = _literal(alias)
        else:
            root = ""
            for scope in reversed(scopes):
                root = root or next((d.words[-1] for d in inside.get(scope, ()) if d.words[:1] == ("root",)), "")
            if not root:
                continue
            served = _join(root, location if entry.words[1].startswith("~") else entry.words[-1])
        if _holds(served, folder):
            found.append((" ".join(entry.words), entry.line))
    return found
