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

``inspect`` sorts each proxy file into ``sends`` (done), ``ready`` (the
generated app route, which ``migrate`` rewrites) or ``custom`` (reported, never
rewritten). ``migrate`` also brings the stamps of a schema 5 stack to 6.
"""

from __future__ import annotations

import re
import subprocess
from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple

from . import media_migration
from .stack_cleanup import StackCleanupError, _project_file
from .stack_schema import STAMPED_FILES, preview_diff, restamp_secrets, restamp_step, secrets_note

#: The first DjangoLux that lets the proxy send, and whose contract is schema 6.
FLOOR = (1, 19, 0)
LEGACY_SCHEMA, TARGET_SCHEMA = 5, 6
HEADER = "X-Dlux-Send-From"
ROUTE = "/_dlux_send/"
MEDIA_ROOT = "/app/media"

SENDS, READY, CUSTOM = "sends", "ready", "custom"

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


def _caddy_app_line(lines: Sequence[str]) -> Optional[int]:
    """The index of the route to the app: the one bare ``reverse_proxy`` outside a ``handle`` block, or None."""
    blocks: List[str] = []
    found = []
    for index, line in enumerate(lines):
        stripped = line.strip()
        if stripped.startswith("#"):
            continue
        if stripped == "}":
            if blocks:
                blocks.pop()
        elif stripped.endswith("{"):
            blocks.append(stripped[:-1].strip())
        elif _CADDY_APP_ROUTE.match(line.rstrip("\r\n")) and (
            len(blocks) == 1 or (len(blocks) == 2 and blocks[1] == "route")
        ):
            found.append(index)
    return found[0] if len(found) == 1 else None


def migrate_caddyfile(contents: str) -> str:
    lines = contents.splitlines(keepends=True)
    index = _caddy_app_line(lines)
    if index is None or f"root * {MEDIA_ROOT}" not in _live(contents):
        raise StackCleanupError("The Caddyfile has no single generated `reverse_proxy` line to the app to extend.")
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
    """``sends``, ``ready`` or ``custom``."""
    live = _live(contents)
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
    found: Dict[str, List[str]] = {SENDS: [], READY: [], CUSTOM: []}
    for relative, path, kind in media_migration._proxy_files(Path(project_root)):
        found[classify(path.read_text(encoding="utf-8"), kind)].append(str(relative))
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
        text = path.read_text(encoding="utf-8")
        state = classify(text, kind)
        custom = custom or state == CUSTOM
        if state == READY:
            updates[path.resolve()] = _rewrite(text, kind)
    schema, _why = stack_layout.layout_schema(project_root, compose_files)
    if not custom and schema is not None and schema >= LEGACY_SCHEMA:
        for path in (*sources, *(project_root / relative for relative in STAMPED_FILES)):
            path = path.resolve()
            if not path.is_file():
                continue
            restamped = restamp_step(
                updates.get(path, path.read_text(encoding="utf-8")), LEGACY_SCHEMA, TARGET_SCHEMA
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
) -> Dict[str, Any]:
    project_root = Path(project_dir).resolve()
    sources, updates = _plan(project_root, compose_files)
    return media_migration.apply_proxy_updates(
        project_root, sources, updates, archive_name="send-files",
        environment=environment, command_runner=command_runner,
    )
