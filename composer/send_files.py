"""Let the proxy send the stored files DjangoLux has approved (stack schema 6).

A document, a backup or a finished report goes out through DjangoLux, which
checks who asks. Until schema 6 the app also sent the bytes, and each download
held one of its few threads: six slow ones stopped a generated stack behind
Caddy. The schema 6 proxy tells the app on every request which folder it can
send from (``X-Dlux-Send-From``), and DjangoLux 1.19+ answers with an empty
response whose ``X-Accel-Redirect`` names the file.

The proxy file carries the whole agreement, so nothing can disagree: an older
DjangoLux ignores the header and sends the file itself, and so does a newer one
behind a proxy that does not set it. The step still waits for 1.19, because the
stamp it writes is the one that release expects.

Whoever answers on that route names the file Caddy sends, so it belongs on the app's
own upstream (the ``web`` service) and on no other. ``inspect`` sorts each proxy file into
``sends`` (done), ``ready`` (the generated app route, which ``migrate`` rewrites),
``custom`` (reported, never rewritten) or ``misplaced`` (the route is on another
upstream). ``migrate`` also brings the stamps of a schema 5 stack to 6.
"""

from __future__ import annotations

import re
import subprocess
from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple

from . import media_migration, proxy_syntax
from .safe_files import read_stack_text
from .stack_cleanup import StackCleanupError, _project_file
from .stack_schema import STAMPED_FILES, preview_diff, restamp_secrets, restamp_step, secrets_note

#: The first DjangoLux that lets the proxy send, and whose contract is schema 6.
FLOOR = (1, 19, 0)
LEGACY_SCHEMA, TARGET_SCHEMA = 5, 6
HEADER = "X-Dlux-Send-From"
ROUTE = "/_dlux_send/"
MEDIA_ROOT = "/app/media"

APP_SERVICE = "web"

SENDS, READY, CUSTOM, MISPLACED = "sends", "ready", "custom", "misplaced"

_CADDY_APP_ROUTE = re.compile(r"^([ \t]*)reverse_proxy[ \t]+([^\s{]+)[ \t]*$")
_NGINX_APP_ROUTE = re.compile(r"^[ \t]*location / \{[ \t]*$", re.M)

_CADDY_NOTE = (
    "Stored files the app has approved (documents, backups, finished reports)",
    "are sent by Caddy, so a slow download does not hold one of the app's few",
    "threads. X-Dlux-Send-From tells the app which folder Caddy can send from,",
    "and overwrites any value a client sends; the app then answers with an",
    "empty response that names the file. Its own headers are kept. Composer's",
    "stored-files check looks for this header by name: keep it.",
    "(nginx: proxy_set_header X-Dlux-Send-From; location /_dlux_send/)",
)
_NGINX_NOTE = (
    "Stored files the app has approved (documents, backups, finished reports), sent",
    "by nginx so a slow download does not hold one of the app's few threads: the app",
    "answers with an empty response whose X-Accel-Redirect names the file. nginx keeps",
    "the app's type, file name and caching headers itself; the rest are repeated here.",
    "Composer's stored-files check looks for this location by name: keep it.",
)
#: The app's headers nginx drops when it sends the file; Caddy copies them all.
_NGINX_KEPT_HEADERS = (
    "X-Content-Type-Options", "Content-Security-Policy", "X-Frame-Options", "Referrer-Policy",
    "Cross-Origin-Opener-Policy", "Strict-Transport-Security", "X-Content-SHA256",
)


def caddy_app_route(indent: str, upstream: str) -> str:
    """The app route that sends files; DjangoLux's scaffold Caddyfile carries the same."""
    lines = [
        f"reverse_proxy {upstream} {{",
        f"\theader_up {HEADER} {MEDIA_ROOT}",
        f"\t@dlux_send header X-Accel-Redirect {ROUTE}*",
        "\thandle_response @dlux_send {",
        f"\t\troot * {MEDIA_ROOT}",
        "\t\trewrite * {rp.header.X-Accel-Redirect}",
        f"\t\turi strip_prefix {ROUTE.rstrip('/')}",
        "\t\tcopy_response_headers {",
        "\t\t\texclude X-Accel-Redirect Content-Length",
        "\t\t}",
        "\t\tfile_server",
        "\t}",
        "}",
    ]
    return "".join(f"{indent}{line}\n" for line in lines)


def nginx_header_lines(indent: str) -> str:
    return (
        f"{indent}# The folder nginx can send stored files from (see {ROUTE}). Always set\n"
        f"{indent}# here, so a client cannot supply its own.\n"
        f"{indent}proxy_set_header {HEADER} {MEDIA_ROOT};\n"
    )


def nginx_send_location(indent: str) -> str:
    """The internal location that sends; DjangoLux's scaffold nginx template carries the same."""
    lines = [
        *(f"# {line}" for line in _NGINX_NOTE),
        f"location {ROUTE} {{",
        "    internal;",
        f"    alias {MEDIA_ROOT}/;",
        *(f"    add_header {name} $upstream_http_{name.lower().replace('-', '_')};" for name in _NGINX_KEPT_HEADERS),
        "}",
    ]
    return "".join(f"{indent}{line}\n" for line in lines)


def _live(contents: str) -> str:
    return "\n".join(line for line in contents.splitlines() if not line.lstrip().startswith("#"))


def _host(upstream: str) -> str:
    return upstream.split("://", 1)[-1].rsplit(":", 1)[0]


def _caddy_app_line(contents: str) -> Optional[int]:
    """The line of the generated route to the app, or None.

    It is the only route in the file that sends everything to ``web``: directly in a
    site or in its ``route``, with that one upstream and no options. A second one, one
    in a snippet or one with options of its own is the operator's to extend, and so is
    a site that sends everything to two services.
    """
    read = proxy_syntax.caddy(contents)
    routes, sites = [], []
    for entry in read or ():
        words = entry.words
        if words[:1] != ("reverse_proxy",) or any(len(block) > 1 or block not in (("route",), ("handle",))
                                                  for block in entry.blocks[1:]):
            continue
        if len(words) > 1 and (words[1].startswith(("/", "@"))):
            continue
        sites.append(entry.parents[:1])
        named = [inner.words for inner in read if entry.opens and entry.opens in inner.parents]
        if any(re.search(rf"\b{APP_SERVICE}\b", word) for line in (words[1:], *named) for word in line):
            routes.append(entry)
    if len(routes) != 1:
        return None
    (entry,) = routes
    site = entry.blocks[0] if entry.blocks else ()
    if sites.count(entry.parents[:1]) > 1 or not site or site[0].startswith(("(", "&")) or ("handle",) in entry.blocks or entry.opens:
        return None
    match = _CADDY_APP_ROUTE.match(contents.splitlines()[entry.line])
    return entry.line if match and _host(match.group(2)) == APP_SERVICE else None


def _misplaced(contents: str, kind: str) -> bool:
    """Does an upstream that is not the app carry the route, so that it names the files Caddy sends?"""
    if kind != "caddy":
        return False
    read = proxy_syntax.caddy(contents) or []
    inside = {entry.opens: [inner.words for inner in read if inner.parents[-1:] == (entry.opens,)]
              for entry in read if entry.opens}
    apps = {APP_SERVICE} | {
        _host(entry.words[-1]) for entry in read if entry.words[:1] == ("forward_auth",) and len(entry.words) > 1
        and any(words[:2] == ("uri", media_migration.ACCESS_URI) for words in inside.get(entry.opens, ()))
    }
    for entry in read:
        lines = inside.get(entry.opens, ()) if entry.words[:1] == ("reverse_proxy",) else ()
        if any(words[:2] == ("header_up", HEADER) for words in lines):
            upstreams = [word for word in entry.words[1:] if not word.startswith(("/", "@")) and word != "*"]
            upstreams += [word for words in lines if words[:1] == ("to",) for word in words[1:]]
            if any("{" not in word and _host(word) not in apps for word in upstreams):
                return True
    return False


def migrate_caddyfile(contents: str) -> str:
    lines = contents.splitlines(keepends=True)
    index = _caddy_app_line(contents)
    if index is None or f"root * {MEDIA_ROOT}" not in _live(contents):
        raise StackCleanupError("The Caddyfile has no single generated `reverse_proxy web:8000` line to extend.")
    indent, upstream = _CADDY_APP_ROUTE.match(lines[index].rstrip("\r\n")).groups()
    note = "".join(f"{indent}# {line}\n" for line in _CADDY_NOTE)
    if index and lines[index - 1].lstrip().startswith("#"):
        note = f"{indent}#\n{note}"
    lines[index] = note + caddy_app_route(indent, upstream)
    return "".join(lines)


def migrate_nginx(contents: str) -> str:
    block = media_migration._block(contents, _NGINX_APP_ROUTE)
    body = contents[block[0]:block[1]] if block else ""
    headers = list(re.finditer(r"^([ \t]*)proxy_set_header [^\n]*;[ \t]*\n", body, re.M))
    # Without its own proxy_set_header lines the location inherits the server's, and one
    # line added here would drop them all.
    if not headers or not re.search(r"^[ \t]*proxy_pass http://", body, re.M) or "root /app;" not in _live(contents):
        raise StackCleanupError("The nginx template has no generated `location / {` to the app to extend.")
    at = block[0] + headers[-1].end()
    return (
        contents[:at] + nginx_header_lines(headers[-1].group(1)) + contents[at:block[1]]
        + "\n" + nginx_send_location(block[2]) + contents[block[1]:]
    )


def _rewrite(contents: str, kind: str) -> str:
    return migrate_caddyfile(contents) if kind == "caddy" else migrate_nginx(contents)


def classify(contents: str, kind: str) -> str:
    """``sends``, ``ready``, ``custom`` or ``misplaced``."""
    live = _live(contents)
    if _misplaced(contents, kind):
        return MISPLACED
    if HEADER in live and ROUTE in live:
        return SENDS
    if HEADER in live or ROUTE in live:
        return CUSTOM
    try:
        _rewrite(contents, kind)
    except StackCleanupError:
        return CUSTOM
    return READY


def inspect(project_root: Path) -> Dict[str, List[str]]:
    """The project's proxy files by state. Reads files only."""
    found: Dict[str, List[str]] = {SENDS: [], READY: [], CUSTOM: [], MISPLACED: []}
    for relative, path, kind in media_migration._proxy_files(Path(project_root)):
        found[classify(read_stack_text(path), kind)].append(str(relative))
    return found


def _sources(project_root: Path, compose_files: Sequence[str], strict: bool) -> List[Path]:
    sources = []
    for value in compose_files:
        try:
            sources.append(_project_file(project_root, value))
        except StackCleanupError:
            if strict:
                raise
    return sources


def _plan(
    project_root: Path, compose_files: Sequence[str], strict: bool = True
) -> Tuple[List[Path], Dict[Path, str]]:
    from . import stack_layout

    sources = _sources(project_root, compose_files, strict)
    updates: Dict[Path, str] = {}
    custom = False
    for _relative, path, kind in media_migration._proxy_files(project_root):
        text = read_stack_text(path)
        state = classify(text, kind)
        custom = custom or state in (CUSTOM, MISPLACED)
        if state == READY:
            updates[path.resolve()] = _rewrite(text, kind)
    schema, _why = stack_layout.layout_schema(project_root, compose_files)
    if not custom and schema is not None and schema >= LEGACY_SCHEMA:
        for path in (*sources, *(project_root / relative for relative in STAMPED_FILES)):
            path = path.resolve()
            if not path.is_file():
                continue
            restamped = restamp_step(
                updates.get(path, read_stack_text(path)), LEGACY_SCHEMA, TARGET_SCHEMA
            )
            if restamped is not None:
                updates[path] = restamped
        restamp_secrets(project_root, updates, LEGACY_SCHEMA, TARGET_SCHEMA)
    return sources, updates


def preview(project_dir: str, compose_files: Sequence[str]) -> Dict[str, Any]:
    """What ``migrate`` would change, as unified diffs. Writes nothing."""
    project_root = Path(project_dir).resolve()
    _compose, updates = _plan(project_root, compose_files, strict=False)
    if not updates:
        return {"files": [], "diff": "", "note": ""}
    secrets = secrets_note(project_root, updates, TARGET_SCHEMA)
    return {
        "files": sorted(str(path.relative_to(project_root)) for path in updates),
        "diff": preview_diff(project_root, updates),
        "note": " ".join(
            ["The proxy config is validated first; the proxy is then recreated so it reads it."]
            + ([secrets] if secrets else [])
        ),
    }


def migrate(
    project_dir: str,
    compose_files: Sequence[str],
    *,
    environment: Mapping[str, str] | None = None,
    command_runner=subprocess.run,
    recreate: bool = True,
) -> Dict[str, Any]:
    project_root = Path(project_dir).resolve()
    sources, updates = _plan(project_root, compose_files)
    return media_migration.apply_proxy_updates(
        project_root, sources, updates, archive_name="send-files",
        environment=environment, command_runner=command_runner, recreate=recreate,
    )
