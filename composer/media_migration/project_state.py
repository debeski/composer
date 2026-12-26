"""The proxy files of one project and what is wrong with each, with the words that tell an operator what to do by hand. Reads files only."""

from __future__ import annotations

from pathlib import Path
from typing import Any, Dict, Mapping, Sequence

from .. import proxy_syntax
from ..proxy_cleanup import OLD_NGINX_FILES, old_proxy_files
from ..safe_files import read_stack_text
from .access_rules import classify, CUSTOM, LEGACY, may_be_closed, open_routes, PRIVATE
from .generated_routes import MEDIA_ACCESS_FLOOR
from .own_routes import own_routes, OwnRoute
from .serving_headers import _hardenable, serving_gaps

CADDYFILE = Path(".proxy") / "Caddyfile"
NGINX_TEMPLATE = Path(".proxy") / "default.conf.template"
SITES = Path(".proxy") / "sites"


def _proxy_files(project_root: Path):
    for relative, kind in ((CADDYFILE, "caddy"), (NGINX_TEMPLATE, "nginx")):
        path = project_root / relative
        if path.is_file():
            yield relative, path, kind


def old_proxy_way_out(names: Sequence[str], running: Sequence[int] | None = None) -> str:
    """What to do about an exposed file of ``old_proxy_files``, which ``migrate`` does not rewrite."""
    floor = ".".join(map(str, MEDIA_ACCESS_FLOOR))
    first = "" if running is not None and tuple(running) >= MEDIA_ACCESS_FLOOR else (
        f"put DjangoLux on {floor} or later, then "
    )
    return (
        f"Composer does not rewrite {', '.join(names)}, a proxy file from before DjangoLux 1.4.9. Close it now: put "
        "'return 404;' in place of 'alias /app/media/;' and run './start.sh restart nginx'. Nobody can open a stored "
        f"file then, logos included. To bring them back, {first}replace the nginx service and .nginx/ with the caddy "
        "service and .proxy/ of a fresh 'python -m dlux startproject'. docs/proxy.md (a proxy file in .nginx/) has the "
        "steps: caddy needs nginx's networks, and the old nginx container has to go first, since it holds the port. "
        "If nothing uses the file any more, move .nginx/ out of the project folder instead."
    )


def by_hand_reason(state: Mapping[str, Any]) -> str:
    """Why ``check --fix`` cannot bring the proxy of ``inspect``'s ``state`` to stack schema 4, or ``""``."""
    old = [name for name in state["old"] if state["files"][name] != PRIVATE]
    if old:
        return f"{', '.join(old)} is from before DjangoLux 1.4.9 and has to be replaced by hand (docs/proxy.md, a proxy file in .nginx/)"
    if state["custom"]:
        return (
            f"{', '.join(state['custom'])} has its own /media/ rules, which Composer cannot place in a schema; replace "
            "them by hand with the /media/ blocks of a fresh 'python -m dlux startproject' (docs/check.md, stored-files)"
        )
    return ""


def inspect(project_root: Path, compose_files: Sequence[str] | None = None) -> Dict[str, Any]:
    """Each proxy file's ``/media/`` state; ``exposed`` when any still has the generated public block.

    ``rewritable`` lists the exposed files ``migrate`` can rewrite, ``old`` those of ``files`` it never does,
    picked by the active ``compose_files`` (`old_proxy_files`).

    ``open`` maps a file to the other routes that hand out the media folder (`open_routes`); ``unsure`` lists the
    custom files among them with a refusal that may close it all the same.

    ``gaps`` maps each private file to what it does not send (`serving_gaps`);
    ``hardenable`` lists those `harden` can complete, the rest need a human.

    ``own`` maps a private file, or a file in ``.proxy/sites/``, to the project's own routes that do not send every
    header (`own_routes`). They count for no repair and no schema.
    """
    files, gaps, hardenable, opened, own, unsure = {}, {}, [], {}, {}, []
    caddyfile = project_root / CADDYFILE
    snippets = proxy_syntax.caddy_snippets(read_stack_text(caddyfile)) if caddyfile.is_file() else {}
    for path in sorted((project_root / SITES).glob("*.caddy")):
        text = read_stack_text(path) if path.is_file() else ""
        known = {**snippets, **proxy_syntax.caddy_snippets(text)}
        if routes := open_routes(text, "caddy", known):
            opened[str(SITES / path.name)] = routes
        elif lacking := own_routes(text, "caddy", known, site=True):
            own[str(SITES / path.name)] = lacking
    old = [(relative, project_root / relative, "nginx") for relative in old_proxy_files(project_root, compose_files)]
    for relative, path, kind in (*_proxy_files(project_root), *old):
        contents = read_stack_text(path)
        state = classify(contents, kind)
        if routes := open_routes(contents, kind):
            opened[str(relative)] = routes
        if not state:
            continue
        files[str(relative)] = state
        if state == CUSTOM and routes and may_be_closed(contents, kind):
            unsure.append(str(relative))
        if state == PRIVATE and (missing := serving_gaps(contents, kind)):
            gaps[str(relative)] = missing
            if relative not in OLD_NGINX_FILES and _hardenable(contents, kind):
                hardenable.append(str(relative))
        if state == PRIVATE and (lacking := own_routes(contents, kind)):
            own[str(relative)] = lacking
    outdated = sorted(str(relative) for relative, _path, _kind in old if str(relative) in files)
    return {
        "exposed": LEGACY in files.values(),
        "rewritable": sorted(name for name, state in files.items() if state == LEGACY and name not in outdated),
        "old": outdated,
        "custom": sorted(name for name, state in files.items() if state == CUSTOM),
        "files": files,
        "open": dict(sorted(opened.items())),
        "unsure": sorted(unsure),
        "gaps": gaps,
        "hardenable": sorted(hardenable),
        "own": dict(sorted(own.items())),
    }


def describe_open(state: Mapping[str, Any]) -> str:
    """``.proxy/Caddyfile line 12 (other.example.com)`` for each open route of ``inspect``'s ``state``."""
    return ", ".join(
        f"{name} line {line} ({where})" for name, routes in state["open"].items() for where, line in routes
    )


def describe_own(state: Mapping[str, Any]) -> str:
    """What each of the project's own routes in ``inspect``'s ``state`` lacks, by file and line."""

    def one(name: str, route: OwnRoute) -> str:
        if not route.where:
            return f"{name} asks the app about stored files, but shows no route that sends them"
        return f"{name} line {route.line} ({route.where}) does not show {', '.join(route.missing)}"

    return "; ".join(one(name, route) for name, routes in state["own"].items() for route in routes)
