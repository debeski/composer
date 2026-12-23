"""Faults of a Compose file that Compose refuses for certain, found without a YAML parser.

A tab in the indentation and a key given twice in one mapping. Text inside quotes,
flow collections and block scalars is skipped, and a construct this does not follow
ends the reading, so what it reports is there.
"""

import re
from typing import List, Tuple

_KEY = re.compile(r"""("(?:[^"\\]|\\.)*"|'(?:[^']|'')*'|[^\s"'\[\]{}#&*!|>%@`?-][^#]*?|-[^\s#][^#]*?)[ \t]*:(?=[ \t]|$)""")
_BLOCK_SCALAR = re.compile(r"(?:[&!][^\s]+[ \t]+)*[|>][-+0-9]*[ \t]*(?:#.*)?$")
_QUOTED = re.compile(r"\"(?:[^\"\\]|\\.)*\"|'(?:[^']|'')*'")


def _open(text: str) -> Tuple[int, str]:
    """``(depth, quote)`` left open at the end of ``text``: flow brackets, and an unfinished quote."""
    bare = _QUOTED.sub("", text)
    depth = 0
    for index, char in enumerate(bare):
        if char in "\"'" and (index == 0 or bare[index - 1] in " \t[{,:"):
            return depth, char
        if char == "#" and (index == 0 or bare[index - 1] in " \t"):
            break
        depth += (char in "[{") - (char in "]}")
    return depth, ""


def find(text: str) -> List[Tuple[int, str]]:
    """``(line, what)`` of each fault, lines counted from 1."""
    faults: List[Tuple[int, str]] = []
    scopes: List[Tuple[int, dict]] = []
    lines = text.split("\n")
    number = 0
    scalar = -1
    while number < len(lines):
        line = lines[number].rstrip("\r")
        number += 1
        body = line.lstrip(" \t")
        indent = len(line) - len(line.lstrip(" "))
        if not body:
            continue
        if scalar >= 0:
            if indent > scalar:
                continue
            scalar = -1
        if body.startswith("#"):
            continue
        if line[indent] == "\t":
            faults.append((number, "a tab in the indentation"))
            return faults
        if line.startswith(("---", "...", "%")):
            scopes = []
            continue
        if body.startswith("? "):
            return faults
        owner = indent
        while re.match(r"-(?:[ \t]|$)", line[indent:]):
            scopes = [scope for scope in scopes if scope[0] <= indent]
            owner = indent
            rest = line[indent + 1:]
            indent += 1 + len(rest) - len(rest.lstrip(" \t"))
            if not rest.strip():
                break
        value = line[indent:]
        match = _KEY.match(value)
        if match:
            scopes = [scope for scope in scopes if scope[0] <= indent]
            if not scopes or scopes[-1][0] < indent:
                scopes.append((indent, {}))
            key = match.group(1).strip("\"'")
            keys = scopes[-1][1]
            if key in keys and key != "<<":
                faults.append((number, f"'{key}' for the second time (first on line {keys[key]})"))
            keys.setdefault(key, number)
            owner = indent
            value = value[match.end():].strip()
        if _BLOCK_SCALAR.match(value):
            scalar = owner
            continue
        depth, quote = _open(value)
        while (depth > 0 or quote) and number < len(lines):
            value += "\n" + lines[number]
            number += 1
            depth, quote = _open(value)
        if depth or quote:
            return faults
    return faults
