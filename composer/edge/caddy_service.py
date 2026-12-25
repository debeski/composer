"""The caddy service in the Compose file: the bind address on its ports, port 443, the HTTPS variables and the sites mount, and the ports a resolved stack still publishes elsewhere."""

from __future__ import annotations

import ipaddress
import re
from typing import Any, List, Mapping

from ..stack_cleanup import StackCleanupError
from ..worker_migration import _inline_value, _span, _split_block, WorkerMigrationError
from .https_choice import BIND, EMAIL, HTTPS

DIRECT_PROXY = "DLUX_FRONT_PROXY_HTTPS"
SERVICE = "caddy"

_PREFIX = "${CADDY_BIND:+${CADDY_BIND}:}"
PORT_80 = f'      - "{_PREFIX}${{CADDY_PORT:-${{NGINX_PORT:-80}}}}:80"\n'
PORTS_443 = (f'      - "{_PREFIX}443:443"\n', f'      - "{_PREFIX}443:443/udp"\n')
_LONG_PORT_80 = re.compile(
    r"""^      - target: 80\n        published: "\$\{CADDY_PORT:-(?:\$\{NGINX_PORT:-80\}|80)\}"\n        protocol: tcp\n""", re.M
)
ENVIRONMENT = (
    (HTTPS, f"${{{HTTPS}:-off}}"), (EMAIL, f"${{{EMAIL}:-}}"), (DIRECT_PROXY, "${DLUX_FRONT_PROXY:-}"),
)
CADDYFILE_MOUNT = "      - ./.proxy/Caddyfile:/etc/caddy/Caddyfile:ro\n"
SITES_MOUNT = "      - ./.proxy/sites:/etc/caddy/sites:ro\n"


class EdgeError(StackCleanupError):
    """The stack is not in a shape this rewrite recognizes."""


def _caddy_entries(contents: str):
    span = _span(contents, SERVICE)
    if span is None:
        return None
    try:
        return (span, *_split_block(contents[span[0]:span[1]]))
    except WorkerMigrationError as exc:
        raise EdgeError(f"Composer cannot edit the caddy service's layout ({exc}).") from exc


def migrate_compose(contents: str, *, secure: bool, bind: bool) -> str:
    """``contents`` with the bind address on Caddy's ports and, with HTTPS, port 443 and its settings. Idempotent."""
    found = _caddy_entries(contents)
    if found is None:
        raise EdgeError("No caddy service in the Compose file.")
    (start, end), header, entries, trailer = found
    by_key = {entry[0]: entry for entry in entries}
    ports = by_key.get("ports")
    if ports is None or _inline_value(ports[1]):
        raise EdgeError("caddy publishes no port in a form Composer knows; add the port lines by hand.")
    if bind or secure:
        ports[1] = _LONG_PORT_80.sub(lambda _match: PORT_80, ports[1])
    if bind and BIND not in _live(ports[1]):
        raise EdgeError(f"caddy's port 80 is not the generated line; put {BIND} in it by hand.")
    if secure:
        if not re.search(r"(?m)\b443\b", _live(ports[1])):
            for line in PORTS_443:
                commented = line.replace("      - ", "      # - ", 1)
                if commented in ports[1]:
                    ports[1] = ports[1].replace(commented, line)
                else:
                    ports[1] = ports[1].rstrip("\n") + "\n" + line
        environment = by_key.get("environment")
        if environment is None or _inline_value(environment[1]) or re.search(r"(?m)^      - ", environment[1]):
            raise EdgeError("caddy's environment is not the generated mapping; add the HTTPS variables by hand.")
        missing = "".join(
            f'      {key}: "{value}"\n' for key, value in ENVIRONMENT
            if not re.search(rf"(?m)^      {key}:", environment[1])
        )
        environment[1] = environment[1].rstrip("\n") + "\n" + missing
        volumes = by_key.get("volumes")
        if volumes is None or CADDYFILE_MOUNT not in volumes[1] and "/etc/caddy/sites" not in volumes[1]:
            raise EdgeError("caddy does not mount .proxy/Caddyfile as generated; mount .proxy/sites by hand.")
        if "/etc/caddy/sites" not in volumes[1]:
            volumes[1] = volumes[1].replace(CADDYFILE_MOUNT, CADDYFILE_MOUNT + SITES_MOUNT, 1)
    return contents[:start] + header + "".join(text for _key, text in entries) + trailer + contents[end:]


def unbound_ports(model: Mapping[str, Any], bind: str) -> List[str]:
    """The ports Caddy publishes beyond ``bind`` in the resolved Compose model, as ``443`` or ``443/udp``."""
    services = model.get("services") if isinstance(model.get("services"), dict) else {}
    wanted = ipaddress.ip_address(bind.strip("[]"))
    found = []
    for port in (services.get(SERVICE) or {}).get("ports") or ():
        if not isinstance(port, dict):
            continue
        try:
            bound = ipaddress.ip_address(str(port.get("host_ip") or "").strip("[]")) == wanted
        except ValueError:
            bound = False
        if not bound:
            protocol = str(port.get("protocol") or "tcp")
            found.append(str(port.get("published") or port.get("target")) + ("" if protocol == "tcp" else f"/{protocol}"))
    return list(dict.fromkeys(found))


def _live(text: str) -> str:
    return "\n".join(line for line in text.splitlines() if not line.lstrip().startswith("#"))
