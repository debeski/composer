"""Which files are the proxy's, and removing the pgAdmin routes that an older scaffold wrote into them."""

import os
import re
from pathlib import Path
from typing import Dict, List, Sequence, Tuple

from .safe_files import read_stack_text


#: The nginx file up to DjangoLux 1.4.8, under both of its names; 1.4.9 moved it to ``.proxy/``.
OLD_NGINX_FILES = (Path(".nginx/default.conf.template"), Path(".nginx/nginx.conf"))
PROXY_ROUTE_FILES = {
    Path(".proxy/Caddyfile"): "caddy",
    Path(".proxy/default.conf.template"): "nginx",
    **{path: "nginx" for path in OLD_NGINX_FILES},
}

# The Compose files are read as text: Composer's image has no YAML parser. What cannot be read counts as "in use".
_UNREAD = "\0"
_DEFAULT = re.compile(r"\$\{\w+:?-([^${}\n]+)\}")
_VARIABLE = re.compile(r"\$\{\w+(?:[:?+-][^${}\n]*)?\}|\$\w+")
_COMMENT = re.compile(r"(?:^|(?<=\s))#.*$", re.M)
_INCLUDE = re.compile(r"""^["']?include["']?[ \t]*:(.*?)(?=^[^\s#-]|\Z)""", re.M | re.S)
_EXTENDS = re.compile(r"""(?:^|[\s{,])["']?extends["']?[ \t]*:""", re.M)
_STORED = re.compile(r"""^["']?(?:configs|secrets)["']?[ \t]*:(.*?)(?=^[^\s#-]|\Z)""", re.M | re.S)
_FILE = re.compile(r"""(?<![\w.-])file["']?[ \t]*:[ \t]*["']?([^\s"',}]+)""")
_WORD = r"""[^\s\[\]{},"':]"""
_YAML_FILE = re.compile(rf"(?<!{_WORD}){_WORD}+\.ya?ml(?!{_WORD})")

_OLD_MOUNT = re.compile(r"(?<![\w.-])\.nginx(?![\w.-])/?([\w.-]*)")
_NEW_MOUNT = re.compile(r"(?<![\w.-])\.proxy(?![\w.-])")
#: Where nginx reads its configuration. Certificates and the like under /etc/nginx/ are not it.
_CONFIG = (
    r"""/(?:etc/nginx(?:/(?:conf\.d|http\.d|templates|sites-enabled)\b|/?(?=[\s"',}:\]]|$))"""
    r"""|(?:[^\s"',:{}/]+/)*nginx\.conf\b|opt/bitnami/nginx/conf\b)"""
)
_SHORT_MOUNT = re.compile(rf"""(?<![^\s"'\[,])([^\s"'\[,]*):{_CONFIG}""", re.M)
_OPTIONS = re.compile(r"""\b(?:bind|volume|tmpfs|image)["']?[ \t]*:[ \t]*\{[^{}]*\}""")
_ENTRY = re.compile(r"^[ \t]*-[ \t]|\{", re.M)
_TARGET = re.compile(rf"""\btarget["']?[ \t]*:[ \t]*["']?{_CONFIG}""", re.M)
_SOURCE = re.compile(r"""\bsource["']?[ \t]*:[ \t]*["']?([^\s,}"']+)""")
#: The file of a named config or the folder of a named volume, from a variable.
_NAMED_UNREAD = re.compile(rf"""(?<![\w.-])(?:file|device)["']?[ \t]*:[ \t]*["']?[^\s"',}}{_UNREAD}$]*[{_UNREAD}$]""")
_SERVICES = re.compile(r"""^["']?services["']?[ \t]*:[ \t]*\n(.*?)(?=^\S|\Z)""", re.M | re.S)
_IMAGE = re.compile(r"""\bimage["']?[ \t]*:[ \t]*["']?([^\s"',}]{1,300})""")

_HEADERS = {
    "caddy": re.compile(r"^\s*handle_path\s+/pgadmin4/\*\s*\{\s*$"),
    "nginx": re.compile(r"^\s*location(?:\s+\^~)?\s+/pgadmin4/\s*\{\s*$"),
}
_REQUIRED = {
    "caddy": ("reverse_proxy pgadmin:80", "x-script-name /pgadmin4"),
    "nginx": ("proxy_pass http://pgadmin:80", "x-script-name /pgadmin4"),
}


def _block_end(lines: list[str], start: int) -> int:
    depth = 0
    opened = False
    for index in range(start, len(lines)):
        code = lines[index].split("#", 1)[0]
        depth += code.count("{")
        if "{" in code:
            opened = True
        depth -= code.count("}")
        if opened and depth == 0:
            return index + 1
    return -1


def _comment_start(lines: list[str], block_start: int) -> int:
    start = block_start
    found = False
    for index in range(block_start - 1, max(-1, block_start - 5), -1):
        stripped = lines[index].strip()
        if not stripped:
            if found:
                start = index
            continue
        if not stripped.startswith("#"):
            break
        if "pgadmin" in stripped.lower():
            found = True
        if found or set(stripped) <= {"#", "-", " "}:
            start = index
    return start if found else block_start


def remove_pgadmin_proxy_route(contents: str, kind: str) -> tuple[str, bool, bool]:
    lines = contents.splitlines(keepends=True)
    matches = [
        index
        for index, line in enumerate(lines)
        if _HEADERS[kind].match(line.rstrip("\r\n"))
    ]
    if not matches:
        return contents, False, False

    ranges = []
    unsupported = False
    for start in matches:
        end = _block_end(lines, start)
        if end < 0:
            unsupported = True
            continue
        body = "".join(lines[start:end]).lower()
        if not all(marker in body for marker in _REQUIRED[kind]):
            unsupported = True
            continue
        ranges.append((_comment_start(lines, start), end))

    if unsupported or len(ranges) != len(matches):
        return contents, False, True

    skipped = {
        index
        for range_start, range_end in ranges
        for index in range(range_start, range_end)
    }
    updated = "".join(line for index, line in enumerate(lines) if index not in skipped)
    return updated, bool(ranges), False


def _readable(text: str) -> str:
    """``text`` without comments, each variable replaced by its default or by ``_UNREAD``."""
    text = text.removeprefix("\ufeff").replace(_UNREAD, "")
    for _depth in range(5):
        text, defaults = _DEFAULT.subn(r"\1", text)
        text, variables = _VARIABLE.subn(_UNREAD, text)
        if not defaults and not variables:
            break
    return _COMMENT.sub("", text)


def _is_unread(value: str) -> bool:
    return _UNREAD in value or "$" in value


def _compose_text(project_root: Path, compose_files: Sequence[str]) -> Tuple[str, bool]:
    """``(text, whole)``: the Compose files and, where they ``include:`` or ``extends:``, the YAML files they name.
    ``whole`` is False when a part of it cannot be read here."""
    waiting = [project_root / value for value in compose_files]
    seen, texts, whole = set(), [], bool(waiting)
    old_folder = Path(os.path.realpath(project_root / ".nginx"))
    while waiting:
        path = waiting.pop()
        real = os.path.realpath(path)
        if real in seen:
            continue
        seen.add(real)
        try:
            text = _readable(read_stack_text(path))
        except OSError:
            whole = False
            continue
        texts.append(text)
        if old_folder in Path(real).parents:  # Its paths do not name the folder.
            whole = False
        included, extends = _INCLUDE.findall(text), _EXTENDS.search(text)
        if not included and not extends:
            continue
        if any("://" in block or _is_unread(block) or not _YAML_FILE.search(block) for block in included):
            whole = False
        names = [name for block in included for name in _YAML_FILE.findall(block)]
        for name in names + (_FILE.findall(_STORED.sub("", text)) if extends else []):
            if _is_unread(name):
                whole = False
            else:
                waiting.append(path.parent / name)
    return "\n".join(texts), whole


def _config_sources(text: str) -> List[str]:
    """What the Compose files mount where nginx reads its configuration."""
    entries = _ENTRY.split(_OPTIONS.sub("", text))
    return _SHORT_MOUNT.findall(text) + [
        source for entry in entries if _TARGET.search(entry) for source in _SOURCE.findall(entry)
    ]


def _may_be_old(source: str, text: str) -> bool:
    """Can this source be an old file or its folder? Only a variable leaves that open."""
    if "/" not in source and not _is_unread(source):
        # A named volume or config: its own entry, or the whole text where that is not a plain block.
        entry = "\n".join(match[0] for match in re.finditer(
            rf"""^([ \t]+)["']?{re.escape(source)}["']?[ \t]*:.*(?:\n(?:\1[ \t].*|[ \t]*$))*""", text, re.M))
        return bool(_NAMED_UNREAD.search(entry if entry and "*" not in entry else text))
    last = source.rstrip("/").rsplit("/", 1)[-1]
    return _is_unread(source) and (_is_unread(last) or last in {path.name for path in OLD_NGINX_FILES})


def _has_nginx(text: str) -> bool:
    """Is there a service named nginx, or one with an nginx image? A network or a label of that name is neither."""
    if any("nginx" in image and "exporter" not in image for image in _IMAGE.findall(text)):
        return True
    for block in _SERVICES.findall(text):
        first = re.search(r"^([ \t]+)\S", block, re.M)
        if first and re.search(rf"""^{first.group(1)}["']?nginx["']?[ \t]*:""", block, re.M):
            return True
    return False


def old_proxy_files(project_root: Path, compose_files: Sequence[str] | None = None) -> List[Path]:
    """The ``OLD_NGINX_FILES`` the stack's proxy can be reading, by its Compose files (default: the base one).

    All of them while the Compose files leave it open: a part or a mount of nginx's configuration that cannot be
    read here. Else those that are mounted, and all again for an nginx that shows no configuration.
    """
    project_root = Path(project_root)
    present = [relative for relative in OLD_NGINX_FILES if (project_root / relative).is_file()]
    if not present:
        return []
    if compose_files is None:
        compose_files = [name for name in ("compose.yml", "docker-compose.yml") if (project_root / name).is_file()][:1]
    text, whole = _compose_text(project_root, compose_files)
    named = set(_OLD_MOUNT.findall(text))
    sources = _config_sources(text)
    if not whole or any(_may_be_old(source, text) for source in sources):
        return present
    if mounted := [relative for relative in present if relative.name in named or "" in named]:
        return mounted
    return present if _has_nginx(text) and not (sources or _NEW_MOUNT.search(text)) else []


def _route_files(project_root: Path, compose_files: Sequence[str] | None):
    """``PROXY_ROUTE_FILES`` that are there, without old ones nothing reads."""
    old = old_proxy_files(project_root, compose_files)
    for relative, kind in PROXY_ROUTE_FILES.items():
        path = project_root / relative
        if path.is_file() and (relative not in OLD_NGINX_FILES or relative in old):
            yield relative, path, kind


def inspect_legacy_proxy_routes(project_dir: str = ".", compose_files: Sequence[str] | None = None) -> Dict[str, list[str]]:
    project_root = Path(project_dir).resolve()
    recognized = []
    unsupported = []
    for relative, path, kind in _route_files(project_root, compose_files):
        contents = read_stack_text(path)
        _, changed, unsafe = remove_pgadmin_proxy_route(contents, kind)
        if changed:
            recognized.append(str(relative))
        elif unsafe:
            unsupported.append(str(relative))
    return {
        "recognized": sorted(recognized),
        "unsupported": sorted(unsupported),
    }


def proxy_route_updates(
    project_root: Path, compose_files: Sequence[str] | None = None,
) -> tuple[Dict[Path, str], list[str]]:
    updates = {}
    unsupported = []
    for relative, path, kind in _route_files(project_root, compose_files):
        contents = read_stack_text(path)
        updated, changed, unsafe = remove_pgadmin_proxy_route(contents, kind)
        if changed:
            updates[path.resolve()] = updated
        elif unsafe:
            unsupported.append(str(relative))
    return updates, sorted(unsupported)
