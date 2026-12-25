"""``check --files [FOLDER]``: judge a folder of stack files with nothing but the files.

A pipeline that ships the stack files can refuse a merge request that would not
deploy, and has no Docker daemon, no secrets file and no running stack to ask. So
this reads text only: the Compose file, the proxy files, the wrappers, the schema
stamps and the Composer pin. ``check`` on the server stays the full one.

A FAIL is certain from the files alone: they cannot start the DjangoLux the project
uses, or serve stored files to everyone. Everything else is a warning, because this
check cannot see what would settle it.
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from . import (
    edge,
    image_pin,
    media_migration,
    proxy_cleanup,
    proxy_syntax,
    send_files,
    stack_files,
    stack_layout,
    worker_migration,
    wrappers,
    yaml_faults,
)
from .safe_files import not_utf8_line, read_stack_text
from .stack_cleanup import StackCleanupError
from .stack_schema import collect_stamps, mixed_line_endings
from .version_gate import STACK_SCHEMA_FLOORS
from .versions import at_least

OK, WARN, FAIL = "ok", "warn", "fail"
COMPOSE_NAMES = ("compose.yml", "docker-compose.yml")
#: ``(first DjangoLux, the oldest Composer it works with)``, from the release manifests.
COMPOSER_FLOORS = (
    ((1, 14, 0), "1.8.0b1"), ((1, 15, 0), "1.9.0b2"), ((1, 16, 0), "1.10.0b1"), ((1, 17, 0), "1.11.0b1"),
)
_BIND = re.compile(r"""(?:^[ \t]+-[ \t]+["']?|\bsource:[ \t]*["']?)(\./\.(?:proxy|nginx)/[^:"'\s,}]+)""", re.M)
_VERSION = re.compile(r"v?(\d+)\.(\d+)(?:\.(\d+))?(?:(?:a|b|rc)\d+)?(?:\.(?:post|dev)\d+)?", re.I)
_PINNED = re.compile(r"django-lux(?:\[[^\]]+\])?\s*==", re.I)
HOW = "Run './start.sh check --fix' in a checkout of the project and commit what it changes"


def _result(level: str, name: str, message: str, fix: str = "") -> Dict[str, Any]:
    return {"level": level, "name": name, "message": message, **({"fix": fix} if fix else {})}


def parse_version(text: str) -> Optional[Tuple[int, int, int]]:
    match = _VERSION.fullmatch(str(text or "").strip())
    return tuple(int(part or 0) for part in match.groups()) if match else None


def project_dlux(folder: Path) -> Tuple[Optional[Tuple[int, int, int]], str]:
    """``(version, where)``: the DjangoLux the project requires, from the folder or the project around it."""
    for place in (folder, folder.parent):
        found = worker_migration.declared_dlux(place)
        if found:
            where = "requirements" if place == folder else f"{place.name}'s requirements"
            return found, where if _is_pinned(place) else f"the lowest version {where} allow; --dlux judges another"
    return None, ""


def _is_pinned(place: Path) -> bool:
    return any(
        _PINNED.search((place / name).read_text(encoding="utf-8", errors="replace"))
        for name in ("requirements.txt", "pyproject.toml") if (place / name).is_file()
    )


def _compose_file(root: Path, compose: str, text: str) -> List[Dict[str, Any]]:
    """What Compose itself would refuse, as far as the text shows it."""
    faults = yaml_faults.find(text)
    if faults:
        shown = "; ".join(f"line {line}: {what}" for line, what in faults[:4])
        return [_result(FAIL, "compose-config", f"Compose does not read {compose}: {shown}.")]
    services = re.search(r"(?ms)^services:[ \t]*(?:#[^\n]*)?\n(.*?)(?=^[^\s#]|\Z)", text)
    if re.search(r"(?m)^include:", text) or (services is None and re.search(r"(?m)^services:", text)):
        return []
    if services and re.search(r"""(?m)^[ ]+["']?web["']?[ \t]*:""", services.group(1)):
        return []
    return [_result(WARN, "compose-config", f"{compose} has no web service, so it does not start DjangoLux.")]


def _needs(dlux: Tuple[int, int, int], floors) -> Any:
    needed = None
    for first, value in floors:
        if dlux >= first:
            needed = value
    return needed


def inspect(folder: str = ".", dlux: str = "") -> List[Dict[str, Any]]:
    """Findings for ``folder``, worst news included. Writes nothing and runs nothing."""
    root = Path(folder).resolve()
    if not root.is_dir():
        return [_result(FAIL, "files", f"{folder} is not a folder.")]
    compose = next((name for name in COMPOSE_NAMES if (root / name).is_file()), "")
    if not compose:
        return [_result(FAIL, "files", f"{folder} has no {' or '.join(COMPOSE_NAMES)}.")]
    results = [_result(OK, "files", f"Judged {folder} by its files alone.")]
    text = (root / compose).read_text(encoding="utf-8", errors="replace")
    version, where = (parse_version(dlux), "--dlux") if dlux else project_dlux(root)
    if dlux and version is None:
        return [_result(FAIL, "files", f"--dlux {dlux} is not a version.")]

    results += _compose_file(root, compose, text)
    results += _schema(root, compose, version, where)
    results += _proxy(root, compose, text)
    results += _composer(root, version)
    results += _wrappers(root)
    named = [compose, ".proxy/Caddyfile", ".proxy/default.conf.template",
             *sorted(str(path.relative_to(root)) for path in (root / ".proxy" / "sites").glob("*.caddy"))]
    wrong = {name: line for name in named if (root / name).is_file() and (line := not_utf8_line(root / name))}
    if wrong:
        results.append(_result(
            FAIL if compose in wrong else WARN, "file-encoding",
            ", ".join(f"{name} line {line}" for name, line in wrong.items()) + ": a letter there is not UTF-8"
            + (", and Compose does not read such a file." if compose in wrong else ", so 'check --fix' does not change the file."),
            "Save the file as UTF-8.",
        ))
    mixed = [name for name in (compose, ".proxy/Caddyfile", ".proxy/default.conf.template")
             if (root / name).is_file() and mixed_line_endings(root / name)]
    if mixed:
        results.append(_result(
            WARN, "line-endings", f"{', '.join(mixed)} mix line endings, so 'check --fix' will not change any stack file.",
            "Convert them to one line-ending style.",
        ))
    return results


def _schema(root: Path, compose: str, version, where: str) -> List[Dict[str, Any]]:
    name = "stack-schema"
    try:
        layout, why = stack_layout.layout_schema(root, [compose])
    except (OSError, StackCleanupError) as exc:
        return [_result(WARN, name, f"Cannot tell which stack schema the files follow: {exc}")]
    stamps = {file: stamp for file, stamp in collect_stamps(str(root), compose).items() if stamp is not None}
    results = []
    if len(set(stamps.values())) > 1:
        shown = ", ".join(f"{file} {stamp}" for file, stamp in sorted(stamps.items()))
        results.append(_result(WARN, name, f"The files are stamped for different stack schemas: {shown}.", f"{HOW}."))
    if layout is None:
        return results + [_result(WARN, name, f"Cannot tell which stack schema the files follow: {why}.")]
    if version is None:
        return results + [_result(
            OK, name, f"The files follow stack schema {layout}. No DjangoLux version was found to compare it with "
            "(requirements.txt, or --dlux).",
        )]
    running = ".".join(map(str, version))
    needed = _needs(version, STACK_SCHEMA_FLOORS)
    if needed and layout < needed:
        by_hand = media_migration.by_hand_reason(media_migration.inspect(root, [compose])) if layout == 3 else ""
        return results + [_result(
            FAIL, name, f"The files follow stack schema {layout} ({why}), and DjangoLux {running} ({where}) needs {needed}.",
            f"First: {by_hand}. Then: {HOW[0].lower()}{HOW[1:]}." if by_hand else f"{HOW}.",
        )]
    if version >= send_files.FLOOR and layout < send_files.TARGET_SCHEMA:
        return results + [_result(
            WARN, name, f"The files follow stack schema {layout} ({why}). DjangoLux {running} runs on it, and has schema "
            f"{send_files.TARGET_SCHEMA}.", f"{HOW}.",
        )]
    return results + [_result(OK, name, f"The files follow stack schema {layout}, which DjangoLux {running} ({where}) runs on.")]


def _proxy(root: Path, compose: str, text: str) -> List[Dict[str, Any]]:
    live = "\n".join(line for line in text.splitlines() if not line.lstrip().startswith("#"))
    missing = sorted({path for path in _BIND.findall(live)
                      if not (root / path).exists() and Path(path) != edge.SITES})
    results = []
    if missing:
        results.append(_result(
            FAIL, "proxy-config", f"The Compose file mounts {', '.join(missing)}, which is not in the folder: Docker would "
            "create an empty directory in its place, and the proxy would not start.",
        ))
    old = [(name, proxy_syntax.nginx) for name in proxy_cleanup.old_proxy_files(root, [compose])]
    for name, read in ((media_migration.CADDYFILE, proxy_syntax.caddy), (media_migration.NGINX_TEMPLATE, proxy_syntax.nginx), *old):
        path = root / name
        if path.is_file() and read(read_stack_text(path)) is None:
            results.append(_result(
                WARN, "proxy-config", f"{name} has a brace or a quote that is not closed, so the proxy refuses it.",
            ))
    state = media_migration.inspect(root, [compose])
    exposed = sorted(name for name, kind in state["files"].items() if kind == media_migration.LEGACY)
    if exposed:
        by_hand = [name for name in exposed if name in state["old"]]
        steps = [f"{HOW}."] if state["rewritable"] else []
        results.append(_result(
            FAIL, "stored-files", f"SECURITY: {', '.join(exposed)} serves every /media/ file without asking the app.",
            " ".join([*steps, media_migration.old_proxy_way_out(by_hand)] if by_hand else steps),
        ))
    if state["open"]:
        results.append(_result(
            WARN if set(state["open"]) <= set(state["custom"]) else FAIL, "stored-files",
            f"SECURITY: the whole media folder is served without asking the app: {media_migration.describe_open(state)}.",
            "Remove that route, or give it the access check of the /media/* route in a fresh project.",
        ))
    elif not exposed and state["custom"]:
        results.append(_result(
            WARN, "stored-files", f"{', '.join(state['custom'])} has its own /media/ rules, which this check cannot judge.",
            f"{media_migration.by_hand_reason(state)}.",
        ))
    if not exposed and not state["open"] and state["gaps"]:
        gaps = "; ".join(f"{file} lacks {', '.join(missing)}" for file, missing in sorted(state["gaps"].items()))
        by_hand = ", ".join(sorted(set(state["gaps"]) - set(state["hardenable"])))
        results.append(_result(
            WARN, "stored-files", f"Stored files are served without every protective header: {gaps}.",
            " ".join([
                *([f"{HOW}."] if state["hardenable"] else []),
                *([f"Add them to {by_hand} by hand from a fresh 'python -m dlux startproject' (docs/check.md, stored-files)."] if by_hand else []),
            ]),
        ))
    if not exposed and not state["open"] and state["own"]:
        results.append(_result(
            WARN, "stored-files", f"Stored files are handed out on a route Composer did not generate: {media_migration.describe_own(state)}.",
            "Copy the headers of a fresh project's /media/ routes into it (docs/proxy.md, how stored files are served).",
        ))
    if not results:
        results.append(_result(OK, "proxy-config", "The proxy files are there, and stored files are asked for."))
    return results


def _composer(root: Path, version) -> List[Dict[str, Any]]:
    results = []
    owner, problem = stack_files.read(root)
    if problem:
        results.append(_result(WARN, "stack-files", f"{problem}."))
    state, pin = image_pin.lock_state(root)
    if state == "unreadable":
        return results + [_result(
            FAIL, "composer-image", f"{image_pin.LOCK_FILENAME} is not a pinned Composer release "
            "(debeski/composer:vX.Y.Z@sha256:...), so the wrapper reads it as no pin at all.",
            "Copy the file './start.sh update self' writes.",
        )]
    if pin is None:
        if owner == stack_files.REPOSITORY:
            results.append(_result(
                WARN, "composer-image", f"The repository owns the stack files and ships no {image_pin.LOCK_FILENAME}, so the "
                "server follows its Composer channel's newest image.",
            ))
        return results
    needed = _needs(version, COMPOSER_FLOORS) if version else None
    if needed and not at_least(pin.version, f">={needed}"):
        return results + [_result(
            FAIL, "composer-image", f"{image_pin.LOCK_FILENAME} pins Composer {pin.version}, and DjangoLux "
            f"{'.'.join(map(str, version))} needs {needed} or later.", "Ship the pin of a newer Composer release.",
        )]
    return results + [_result(OK, "composer-image", f"Pins Composer {pin.version}.")]


def _wrappers(root: Path) -> List[Dict[str, Any]]:
    results = []
    for entry in wrappers.inspect_wrappers(str(root)):
        name, status = entry["name"], entry["status"]
        if status in (wrappers.CURRENT, wrappers.AHEAD):
            results.append(_result(OK, f"wrapper:{name}", f"{name} is wrapper version {entry['version']}."))
            continue
        state = {
            wrappers.MISSING: "is absent", wrappers.UNVERSIONED: "predates wrapper versions",
            wrappers.STALE: f"is wrapper version {entry['version']}; this Composer ships {entry['baked_version']}",
        }.get(status, "was edited")
        results.append(_result(WARN, f"wrapper:{name}", f"{name} {state}.", f"{HOW}."))
    return results
