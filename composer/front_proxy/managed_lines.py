"""The trusted_proxies line of the Caddyfile and the variable in caddy's Compose environment: recognising the generated forms and writing the managed one. Works on text."""

from __future__ import annotations

import re
from typing import Optional

from ..stack_cleanup import StackCleanupError
from ..worker_migration import _inline_value, _span, _split_block, WorkerMigrationError
from .proxy_setting import VARIABLE

SERVICE = "caddy"
CADDY_RANGES = "{$DLUX_FRONT_PROXY:private_ranges}"
COMPOSE_VALUE = "${DLUX_FRONT_PROXY-private_ranges}"

LEGACY, MANAGED, CUSTOM, NONE, MISSING = "legacy", "managed", "custom", "none", "missing"
PASSED, ABSENT, NO_SERVICE = "passed", "absent", "no-service"

_DIRECTIVE = re.compile(r"^[ \t]*trusted_proxies(?:[ \t]|$)")
_LEGACY_LINE = re.compile(r"^([ \t]*)trusted_proxies[ \t]+static[ \t]+private_ranges((?:[ \t]+#.*)?[ \t]*)$")
_MANAGED_LINE = re.compile(
    r"^[ \t]*trusted_proxies[ \t]+static[ \t]+\{\$DLUX_FRONT_PROXY(?::private_ranges|_HTTPS)\}(?:[ \t]+#.*)?[ \t]*$"
)
_ENV_ENTRY = re.compile(
    r"""^[ \t]+(?:-[ \t]+)?["']?DLUX_FRONT_PROXY(?:["']?[ \t]*:(?:[ \t]+|$)|=|["']?[ \t]*$)(.*)$"""
)
_ENVIRONMENT_KEY = re.compile(r"^    environment:")


class FrontProxyError(StackCleanupError):
    """The stack is not in a shape this rewrite recognizes."""


def classify_caddyfile(contents: str) -> str:
    """``legacy``, ``managed``, ``custom`` or ``none`` (no ``trusted_proxies`` directive)."""
    lines = [line for line in contents.splitlines() if _DIRECTIVE.match(line)]
    if not lines:
        return NONE
    if any(not (_LEGACY_LINE.match(line) or _MANAGED_LINE.match(line)) for line in lines):
        return CUSTOM
    return LEGACY if any(_LEGACY_LINE.match(line) for line in lines) else MANAGED


def migrate_caddyfile(contents: str) -> str:
    """The Caddyfile with each generated ``trusted_proxies`` line reading ``DLUX_FRONT_PROXY``."""
    if classify_caddyfile(contents) not in (LEGACY, MANAGED):
        raise FrontProxyError("The Caddyfile has no generated `trusted_proxies static private_ranges` line.")
    rewritten = []
    for line in contents.splitlines(keepends=True):
        body = line.rstrip("\r\n")
        match = _LEGACY_LINE.match(body)
        if match:
            line = f"{match.group(1)}trusted_proxies static {CADDY_RANGES}{match.group(2)}{line[len(body):]}"
        rewritten.append(line)
    return "".join(rewritten)


def _entry_value(raw: str) -> str:
    return raw.split(" #", 1)[0].strip().strip("'\"")


def compose_value(contents: str) -> Optional[str]:
    """The ``DLUX_FRONT_PROXY`` value the caddy service sets, or None when it sets none."""
    span = _span(contents, SERVICE)
    if span is None:
        return None
    values = [
        _entry_value(match.group(1))
        for line in contents[span[0]:span[1]].splitlines()
        if (match := _ENV_ENTRY.match(line))
    ]
    return values[-1] if values else None


def add_compose_variable(contents: str) -> str:
    """The compose file with ``DLUX_FRONT_PROXY`` in the caddy service's environment.

    A block mapping or list gains one entry in its own style and indentation; a
    service with no ``environment`` gets a mapping after ``ports``. Anything else
    (an alias, a flow mapping, an unusual layout) raises ``FrontProxyError``.
    """
    span = _span(contents, SERVICE)
    if span is None:
        raise FrontProxyError("No caddy service to pass DLUX_FRONT_PROXY to.")
    if compose_value(contents) is not None:
        return contents
    start, end = span
    try:
        header, entries, trailer = _split_block(contents[start:end])
    except WorkerMigrationError as exc:
        raise FrontProxyError(f"Composer cannot edit the caddy service's layout ({exc}).") from exc
    environment = next((entry for entry in entries if entry[0] == "environment"), None)
    if environment is None:
        keys = [key for key, _text in entries]
        after = next((keys.index(key) + 1 for key in ("ports", "labels", "restart", "image") if key in keys), 0)
        entries.insert(after, ["environment", f'    environment:\n      {VARIABLE}: "{COMPOSE_VALUE}"\n'])
    else:
        if _inline_value(environment[1]):
            raise FrontProxyError("caddy's environment is not a block mapping or list.")
        lines = environment[1].splitlines(keepends=True)
        key_index = next(index for index, line in enumerate(lines) if _ENVIRONMENT_KEY.match(line))
        body = [
            line for line in lines[key_index + 1:]
            if line.strip() and not line.lstrip().startswith("#")
        ]
        first = body[0] if body else "      "
        indent = first[: len(first) - len(first.lstrip(" "))]
        item = first.strip()
        if item.startswith("-"):
            quote = '"' if item[1:].lstrip().startswith('"') else ""
            added = f"{indent}- {quote}{VARIABLE}={COMPOSE_VALUE}{quote}\n"
        else:
            added = f'{indent}{VARIABLE}: "{COMPOSE_VALUE}"\n'
        last = max(index for index, line in enumerate(lines) if line.strip())
        lines.insert(last + 1, added)
        environment[1] = "".join(lines)
    return contents[:start] + header + "".join(text for _key, text in entries) + trailer + contents[end:]
