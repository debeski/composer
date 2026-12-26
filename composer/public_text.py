"""What a failure may say in the files the proxy serves to anyone during an update: no addresses, and nothing that belongs to the database."""

import ipaddress
import re

_ANSI = re.compile(r"\x1b\[[0-9;?]*[ -/]*[@-~]")
#: In a database's own words, quoted parts are names, addresses and values of rows.
_DATABASE_ERROR = re.compile(
    r"\bdjango\.db\.|\bpsycopg|\b(?:Operational|Programming|Integrity|Data)Error\b|\b(?:FATAL|PANIC|ERROR):  |connection to server at "
    # DjangoLux's migrator prints "MIGRATE FAILED: " and the bare message; psycopg's classes and the commonest messages.
    r"|\bFAILED: |[a-z]Violation\b|duplicate key value|violates [a-z -]+ constraint|invalid input syntax|could not create unique index")
#: A quoted value, also one whose end was cut off; the apostrophe of "isn't" opens none.
_QUOTED = re.compile(r"\"[^\"]*(?:\"|$)|(?<![A-Za-z]{2})'[^']*(?:'|$)|(?<=\)=)\([^)]*(?:\)|$)")
#: The lines PostgreSQL adds below its error: a row, a statement. Django's own "HINT:" has one space after it.
_DATABASE_DETAIL = re.compile(r"^(.*?\b(?:(?:DETAIL|CONTEXT|STATEMENT|LINE \d+):(?=\s)|(?:HINT|QUERY):(?=  ))).*")
#: A row in a detail, and how PostgreSQL goes on after it.
_ROW = re.compile(r"\bDETAIL:\s+(?:Key \(|Failing row contains \()")
_ROW_END = re.compile(r"\)(?:\.$| (?:already exists|is |conflicts ))")
_IPV4 = re.compile(r"\b\d{1,3}(?:\.\d{1,3}){3}\b")
#: No longer than an address: a line may be thousands of colons.
_IPV6 = re.compile(r"(?<![\w:.])(?=[0-9A-Fa-f]{0,4}:[0-9A-Fa-f]{0,4}:)[0-9A-Fa-f:]{2,39}(?![\w:])")
#: A value with line breaks goes on for this many lines at most: one that never ends must not empty the log.
_LONGEST_VALUE = 50


def _ipv6(match) -> str:
    text = match.group()
    try:
        ipaddress.IPv6Address(text)
    except ValueError:
        return text  # a time, "a::b"
    return text if text == "::" else "[address]"


class PublicLines:
    """Lines as they come, each made fit for anyone; a row's value may hold line breaks and go on in the next ones."""

    def __init__(self):
        self._until = None
        self._left = 0

    def line(self, line: str) -> str:
        line = _ANSI.sub("", line)
        if self._until is not None:
            self._left -= 1
            if self._left <= 0 or self._until.search(line):
                self._until = None
            return "[…]"
        whole = not line.rstrip().endswith("…")  # else it was cut, and the next line is another one
        if whole and _ROW.search(line) and not _ROW_END.search(line):
            self._opened(_ROW_END)
        line = _DATABASE_DETAIL.sub(r"\1 […]", _IPV6.sub(_ipv6, _IPV4.sub("[address]", line)))
        if not _DATABASE_ERROR.search(line):
            return line
        if whole and line.count('"') % 2:
            self._opened(re.compile('"'))
        return _QUOTED.sub("[…]", line)

    def _opened(self, until) -> None:
        self._until, self._left = until, _LONGEST_VALUE


def public_text(text: str) -> str:
    """``text`` for a file anyone may read."""
    lines = PublicLines()
    return "\n".join(lines.line(line) for line in str(text or "").splitlines())
