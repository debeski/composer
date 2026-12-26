"""The DLUX_FRONT_PROXY value as the stack reads it, whether Caddy can take it, and Caddy's published port. Reads the secrets file and the environment."""

from __future__ import annotations

import ipaddress
import os
import re
from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional, Tuple

from .. import env_file
from ..stack_schema import secrets_file

VARIABLE = "DLUX_FRONT_PROXY"
PRIVATE_RANGES = "private_ranges"
DEFAULT_SECRETS = ".secrets/.env"
_PREFIX = re.compile(r"[0-9]{1,3}")


def _secrets(project_root: Path) -> Tuple[str, Optional[Dict[str, str]]]:
    """``(relative path, values)`` of the secrets file; values None when it cannot be read."""
    path = secrets_file(project_root)
    if path is None:
        return DEFAULT_SECRETS, None
    try:
        return str(path.relative_to(project_root)), env_file.parse(path.read_bytes().decode("utf-8"))
    except (OSError, ValueError):
        return str(path.relative_to(project_root)), None


def read_setting(project_root: Path, environ: Optional[Mapping[str, str]] = None) -> Dict[str, Any]:
    """``{"set", "value", "quoted", "source", "secrets"}``: the secrets file's value, else the environment's.

    ``./start.sh`` hands the secrets file to Composer with ``docker run --env-file``, which keeps quotes, so
    a quoted value reaches Caddy with its quotes; ``quoted`` reports it and ``value`` is the unquoted text.
    """
    project_root = Path(project_root).resolve()
    label, values = _secrets(project_root)
    environ = os.environ if environ is None else environ
    if values is not None and VARIABLE in values:
        raw, source = values[VARIABLE].strip(), label
    elif VARIABLE in environ:
        raw, source = str(environ[VARIABLE]).strip(), "the environment"
    else:
        return {"set": False, "value": "", "quoted": False, "source": label, "secrets": label}
    value = raw.strip("'\"")
    return {"set": True, "value": value, "quoted": value != raw, "source": source, "secrets": label}


def _valid_range(token: str) -> bool:
    if token == PRIVATE_RANGES:
        return True
    if "%" in token:
        return False
    if "/" in token and not _PREFIX.fullmatch(token.split("/", 1)[1]):
        return False
    try:
        ipaddress.ip_network(token, strict=False)
    except ValueError:
        return False
    return True


def parse_ranges(value: str) -> Tuple[List[str], List[str]]:
    """``(entries, invalid entries)`` of a ``DLUX_FRONT_PROXY`` value."""
    entries = value.split()
    return entries, [entry for entry in entries if not _valid_range(entry)]


def published_port(project_root: Path, environ: Optional[Mapping[str, str]] = None) -> str:
    """Caddy's published port as the generated compose reads it: ``CADDY_PORT``, ``NGINX_PORT``, 80."""
    _label, values = _secrets(Path(project_root).resolve())
    environ = os.environ if environ is None else environ

    def lookup(name):
        return str(environ.get(name) or (values or {}).get(name) or "").strip().strip("'\"")

    return lookup("CADDY_PORT") or lookup("NGINX_PORT") or "80"


def blocked_reason(project_root: Path, environ: Optional[Mapping[str, str]] = None) -> str:
    """Why ``migrate`` must not hand Caddy the current value, or ``""``."""
    setting = read_setting(project_root, environ)
    if setting["set"] and setting["quoted"]:
        return (
            f"DLUX_FRONT_PROXY in {setting['source']} is in quotes, which reach Caddy as part of the value, and "
            "Caddy would not start with a quoted list. Remove the quotes, then run './start.sh check --fix' again."
        )
    _ranges, invalid = parse_ranges(setting["value"]) if setting["set"] else ([], [])
    if not invalid:
        return ""
    return (
        f"DLUX_FRONT_PROXY in {setting['source']} has entries that are not an IP address, a CIDR range or "
        f"private_ranges ({', '.join(invalid)}), and Caddy would not start with them. Correct it, then run "
        "'./start.sh check --fix' again."
    )
