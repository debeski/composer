"""What a hand-written route is asked for: does it hand out stored files, and which headers do its files need?"""

from __future__ import annotations

import re
from typing import Dict, Iterable, List, Mapping, NamedTuple, Sequence, Set

from ..proxy_syntax import _holds, Directive
from .generated_routes import ACCESS_URI, DISPOSITION, INLINE_MEDIA, MEDIA_CSP_HEADER, MEDIA_FOLDER, MEDIA_HEADERS


class OwnRoute(NamedTuple):
    #: The site or location, or "" for a file that asks the app and shows no route that sends files.
    where: str
    line: int
    missing: List[str]


Blocks = Mapping[int, List[Directive]]


def by_block(entries: Sequence[Directive]) -> Blocks:
    inside: Dict[int, List[Directive]] = {}
    for entry in entries:
        inside.setdefault(entry.parents[-1] if entry.parents else 0, []).append(entry)
    return inside


def is_media(place: str) -> bool:
    """Is ``place`` the media folder, a part of it, or a folder that holds it?"""
    return place.startswith("/") and (_holds(place, MEDIA_FOLDER) or _holds(MEDIA_FOLDER, place))


def asks(directives: Iterable[Directive]) -> bool:
    return any(ACCESS_URI in word for directive in directives for word in directive.words)


def protects(name: str, value: str) -> bool:
    """Does this value do what the generated one does? One with a variable in it cannot be read here and counts."""
    if "$" in value or "{" in value:
        return True
    if name == MEDIA_CSP_HEADER.lower():
        return any(rule in value for rule in ("sandbox", "default-src 'none'", "script-src 'none'"))
    return name != DISPOSITION.lower() or not value.strip().lower().startswith("inline")


def endings(pattern: str) -> Set[str]:
    """The file endings an address must have, in small letters: ``pdf`` of ``/reports/*.pdf``. Empty for any."""
    listed = re.search(r"\\\.(?:\((?:\?:)?([^()]*)\)|([\w?]+))\$$", pattern)
    if listed:
        before = re.sub(r"\([^()]*\)", "", pattern[:listed.start()])
        return set() if "|" in before else {ending.replace("?", "").lower() for ending in (listed[1] or listed[2]).split("|")}
    plain = re.search(r"\.(\w+)$", pattern)
    return {plain[1].lower()} if plain else set()


def is_one_picture(pattern: str) -> bool:
    """One fixed address that ends like a picture or a PDF, such as ``/favicon.ico``: nothing a browser would run."""
    return not re.search(r"[*{\\^$|(\[]", pattern) and endings(pattern) <= set(INLINE_MEDIA) and bool(endings(pattern))


def missing(sent: Set[str], ends: Set[str]) -> List[str]:
    """The headers that are not in ``sent``, of those the generated routes send for files with these endings."""
    spared = set()
    if ends and ends <= set(INLINE_MEDIA):
        spared.add(DISPOSITION)
    if ends == {"pdf"}:
        spared.add(MEDIA_CSP_HEADER)
    return [name for name in MEDIA_HEADERS if name.lower() not in sent and name not in spared]
