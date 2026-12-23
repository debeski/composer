"""HTTPS ended by the stack's own Caddy, and the address its ports listen on.

Both are off in a generated stack: Caddy serves plain HTTP behind a front proxy, on
every address of the server. Two values in the secrets file switch them on:

- ``CADDY_HTTPS``: ``on`` (public certificates, obtained and renewed by Caddy) or
  ``internal`` (Caddy's own authority). It needs a hostname in
  ``CADDY_SITE_ADDRESS`` and port 443, which a generated stack does not publish,
  because another program on the server may hold it;
- ``CADDY_BIND``: one address of the server for Caddy's ports.

DjangoLux 1.19's scaffold carries everything but the published port 443. ``plan``
gives an older generated stack the same lines, and only what the two values ask
for, so a stack that sets neither is never touched. With HTTPS on, visitors reach
Caddy directly: the ``dlux_https_*`` snippets then trust no forwarded header, which
``private_ranges`` (the default behind a front proxy) would let a client on a
private network, or behind Docker's own address, fake.
"""

from __future__ import annotations

import ipaddress
import re
import shutil
import subprocess
from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple

from . import compose_edit, front_proxy
from .env_file import is_quoted
from .safe_files import read_stack_text
from .stack_cleanup import (
    StackCleanupError,
    _active_proxy_mounts,
    _archive_root,
    _compose_args,
    _compose_model,
    _project_file,
    _run,
    _running_services,
    _stage_candidate,
    _validate_proxy_candidates,
)
from .stack_schema import ensure_writable, preview_diff, write_updates
from .worker_migration import WorkerMigrationError, _inline_value, _span, _split_block

HTTPS, BIND, EMAIL, SITE = "CADDY_HTTPS", "CADDY_BIND", "CADDY_ACME_EMAIL", "CADDY_SITE_ADDRESS"
DIRECT_PROXY = "DLUX_FRONT_PROXY_HTTPS"
OFF, ON, INTERNAL = "off", "on", "internal"
MODES = (OFF, ON, INTERNAL)
SERVICE = "caddy"
CADDYFILE = Path(".proxy") / "Caddyfile"
SITES = Path(".proxy") / "sites"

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
SNIPPETS = ("dlux_https_off", "dlux_https_on", "dlux_https_internal")
SITES_IMPORT = "import sites/*.caddy"
_IMPORT = re.compile(r"^[ \t]*import dlux_https_\{\$CADDY_HTTPS:off\}[ \t]*$", re.M)
_HOST = re.compile(r"(?=.{1,253}$)(\*\.)?([a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z0-9-]{2,63}", re.I)

_SHORT_HOST = re.compile(r"[a-z]([a-z0-9-]{0,61}[a-z0-9])?", re.I)


class EdgeError(StackCleanupError):
    """The stack is not in a shape this rewrite recognizes."""


def _value(environment: Mapping[str, Any], key: str) -> str:
    return str(environment.get(key) or "").strip()


def read(environment: Mapping[str, Any]) -> Dict[str, Any]:
    """The two choices as the stack reads them: ``{"https", "bind", "wanted", "problems"}``."""
    https, bind = _value(environment, HTTPS), _value(environment, BIND)
    problems: List[str] = []
    if https and https not in MODES:
        problems.append(
            f"{HTTPS} is in quotes, which Caddy gets as part of the value: remove them" if is_quoted(https)
            else f"{HTTPS}={https}: use off, on or internal"
        )
    if bind and not _valid_bind(bind):
        problems.append(
            f"{BIND} is in quotes, which Docker gets as part of the address: remove them" if is_quoted(bind)
            else f"{BIND}={bind}: use one address of this server, an IPv6 address in square brackets"
        )
    secure = https in (ON, INTERNAL)
    if secure:
        site = _value(environment, SITE)
        names = [name for name in re.split(r"[\s,]+", site) if name]
        wrong = [name for name in names if not _serves_https(name, https)]
        if not names or wrong:
            problems.append(
                f"{SITE} is {site or 'empty'}: HTTPS needs the hostname people open, without a scheme or a port"
                + ("" if https == ON else "; an address or a short name is fine too")
            )
    return {"https": https or OFF, "secure": secure, "bind": bind, "wanted": secure or bool(bind), "problems": problems}


def _valid_bind(value: str) -> bool:
    bracketed = value.startswith("[") and value.endswith("]")
    try:
        address = ipaddress.ip_address(value[1:-1] if bracketed else value)
    except ValueError:
        return False
    return (address.version == 6) == bracketed


def _serves_https(name: str, mode: str = ON) -> bool:
    """A public certificate needs a full hostname; Caddy's own authority signs an address or a short name too."""
    name = name.removeprefix("https://")
    if _HOST.fullmatch(name):
        return not name.replace(".", "").isdigit()
    return mode == INTERNAL and (_valid_bind(name) or bool(_SHORT_HOST.fullmatch(name)))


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


def classify_caddyfile(contents: str) -> str:
    """``switch`` (has the snippets), ``generated`` (the old global block), or ``custom``."""
    live = _live(contents)
    if _IMPORT.search(contents):
        return "switch" if all(f"({name})" in live for name in SNIPPETS) else "custom"
    if any(name in live for name in SNIPPETS):
        return "custom"
    return "generated" if _global_block(contents) else "custom"


def _global_block(contents: str) -> Optional[Tuple[int, int]]:
    """The offsets of the generated global options block, when nothing else was put in it."""
    from .media_migration import _block

    block = _block(contents, re.compile(r"^\{[ \t]*$", re.M))
    if block is None:
        return None
    body = [line.strip() for line in _live(contents[block[0]:block[1]]).splitlines() if line.strip()]
    trusted = [line for line in body if line.startswith("trusted_proxies")]
    expected = ["{", "auto_https off", "servers {", *trusted, "}", "}"]
    if body != expected or len(trusted) != 1 or front_proxy.classify_caddyfile(contents) not in (
        front_proxy.LEGACY, front_proxy.MANAGED
    ):
        return None
    return block[0], block[1]


def caddy_switch() -> str:
    """The snippets and the global block; DjangoLux's scaffold Caddyfile carries the same."""
    return '''\
# HTTPS, chosen by CADDY_HTTPS in .secrets/.env. Composer's https check looks for
# these snippets by name: keep dlux_https_off, dlux_https_on and dlux_https_internal.
#
# off (the default): plain HTTP, no certificates, no ACME. A front proxy / TLS
# terminator (pfSense/HAProxy, another nginx, a cloud LB, ...) is trusted, so its
# X-Forwarded-For / X-Forwarded-Proto are forwarded (client IP appended) instead
# of replaced with the peer address.
# DLUX_FRONT_PROXY in .secrets/.env names the trusted proxies: unset trusts every
# private address, a space-separated list of addresses or networks (no quotes)
# trusts only those, and an empty value trusts none (users reach Caddy directly).
# A client Caddy does not trust cannot spoof either header. The front proxy must
# append the real client IP itself (HAProxy `option forwardfor`, nginx
# `$proxy_add_x_forwarded_for`); dlux's default `trusted_proxy_hops = 1` then
# resolves the real client IP for per-IP login lockout and audit logging.
(dlux_https_off) {
	auto_https off
	servers {
		trusted_proxies static {$DLUX_FRONT_PROXY:private_ranges}
	}
}

# on: a public certificate for every hostname in CADDY_SITE_ADDRESS, obtained and
# renewed by Caddy (the hostname must lead here, and ports 80 and 443 must be
# reachable from the internet); http is redirected to https. Visitors reach Caddy
# directly, so no forwarded header is trusted, private addresses included, unless
# DLUX_FRONT_PROXY names a proxy (a CDN).
(dlux_https_on) {
	email "{$CADDY_ACME_EMAIL}"
	servers {
		trusted_proxies static {$DLUX_FRONT_PROXY_HTTPS}
	}
}

# internal: like on, with certificates from Caddy's own authority, for a network
# without internet. Each device has to trust its root certificate once
# (/data/caddy/pki/authorities/local/root.crt in the caddy container).
(dlux_https_internal) {
	local_certs
	servers {
		trusted_proxies static {$DLUX_FRONT_PROXY_HTTPS}
	}
}

{
	import dlux_https_{$CADDY_HTTPS:off}
}
'''


_OLD_ADVICE = re.compile(
    r"^# To let Caddy terminate TLS itself instead: [^\n]*\n(?:# [^\n]*\n){1,3}(?=#\n)", re.M
)
_ADVICE = """\
# HTTPS ended by Caddy itself is a switch, off by default: CADDY_HTTPS in
# .secrets/.env (see the dlux_https_* snippets), then ./start.sh check --fix.
"""


def migrate_caddyfile(contents: str) -> str:
    state = classify_caddyfile(contents)
    if state == "custom":
        raise EdgeError("The Caddyfile's global block is not the generated one.")
    if state == "generated":
        start, end = _global_block(contents)
        contents = _OLD_ADVICE.sub(_ADVICE, contents[:start], count=1) + caddy_switch() + contents[end:]
    if SITES_IMPORT not in _live(contents):
        contents = contents.rstrip("\n") + f"\n\n# Other sites next to the app, one file each (.proxy/sites/README.md).\n{SITES_IMPORT}\n"
    return contents


def _plan(project_root: Path, compose_files: Sequence[str], environment: Mapping[str, Any], strict: bool):
    """``(sources, updates, why not)``."""
    choice = read(environment)
    sources: List[Path] = []
    for value in compose_files:
        try:
            sources.append(_project_file(project_root, value))
        except StackCleanupError:
            if strict:
                raise
    updates: Dict[Path, str] = {}
    if not choice["wanted"] or choice["problems"]:
        return sources, updates, "; ".join(choice["problems"])
    defining = next((path for path in sources if _span(read_stack_text(path), SERVICE) is not None
                     and "ports" in read_stack_text(path)[slice(*_span(read_stack_text(path), SERVICE))]), None)
    if defining is None:
        return sources, updates, "The stack has no caddy service that publishes a port."
    try:
        text = read_stack_text(defining)
        candidate = migrate_compose(text, secure=choice["secure"], bind=bool(choice["bind"]))
        if candidate != text:
            updates[defining] = candidate
        if choice["secure"]:
            path = (project_root / CADDYFILE).resolve()
            if not path.is_file():
                raise EdgeError(f"There is no {CADDYFILE}.")
            text = read_stack_text(path)
            candidate = migrate_caddyfile(text)
            if candidate != text:
                updates[path] = candidate
    except EdgeError as exc:
        return sources, {}, str(exc)
    return sources, updates, ""


def inspect(project_root, compose_files: Sequence[str], environment: Mapping[str, Any]) -> Dict[str, Any]:
    """The choices, what ``migrate`` would change, and why it cannot. Writes nothing."""
    root = Path(project_root).resolve()
    _sources, updates, blocked = _plan(root, compose_files, environment, strict=False)
    return {
        **read(environment),
        "files": sorted(str(path.relative_to(root)) for path in updates),
        "diff": preview_diff(root, updates) if updates else "",
        "blocked": blocked,
    }


def _only_caddy(change) -> bool:
    """Caddy's ports, its ``.proxy/sites`` mount and the HTTPS variables."""
    path = change[0]
    if len(path) >= 3 and path[:2] == ("services", SERVICE) and path[2] in ("ports", "volumes"):
        return True
    return compose_edit.variable(change)[1] in {key for key, _value in ENVIRONMENT} and path[1] == SERVICE


def migrate(
    project_root,
    compose_files: Sequence[str],
    environment: Mapping[str, Any],
    *,
    command_runner=None,
) -> Dict[str, Any]:
    command_runner = command_runner or subprocess.run
    root = Path(project_root).resolve()
    sources, updates, blocked = _plan(root, compose_files, environment, strict=True)
    if blocked:
        raise EdgeError(blocked)
    result: Dict[str, Any] = {
        "applied": False,
        "files": sorted(str(path.relative_to(root)) for path in updates),
        "backup_root": "",
        "recreated": [],
    }
    if not updates:
        return result
    ensure_writable(root, updates)
    if not shutil.which("docker"):
        raise EdgeError("Docker is required to validate the updated proxy configuration.")
    if read(environment)["secure"]:
        # Docker would create a missing bind folder as root.
        (root / SITES).mkdir(exist_ok=True)
    caddyfile = (root / CADDYFILE).resolve()
    staged: Dict[Path, Path] = {}
    try:
        for path in sources:
            if path in updates:
                staged[path] = _stage_candidate(path, updates[path])
        candidates = [staged.get(path, path) for path in sources]
        model = _compose_model(command_runner, root, candidates, environment, "The updated Compose configuration")
        if any(path in updates for path in sources):
            compose_edit.compare(
                _compose_model(command_runner, root, sources, environment, "The Compose configuration as it is"),
                model, _only_caddy,
            )
        if caddyfile.is_file():
            proxy = {caddyfile: updates.get(caddyfile) or read_stack_text(caddyfile)}
            mounts = [mount for mount in _active_proxy_mounts(model, root, proxy) if mount[0] == SERVICE]
            if mounts:
                staged[caddyfile] = _stage_candidate(caddyfile, proxy[caddyfile])
                _validate_proxy_candidates(command_runner, root, candidates, environment, mounts, staged)
    finally:
        for candidate in staged.values():
            if candidate.exists():
                candidate.unlink()
    archive = _archive_root(root)
    result["backup_root"] = str(archive)
    write_updates(root, updates, archive / "https")
    if SERVICE in _running_services(command_runner, root, sources, environment):
        recreate = _run(
            command_runner, _compose_args(root, sources, "up", "-d", "--no-deps", "--force-recreate", SERVICE),
            root, environment,
        )
        if recreate.returncode != 0:
            detail = str(recreate.stderr or recreate.stdout or "").strip()[:500]
            raise EdgeError(f"Could not recreate {SERVICE}; restore from {archive}: {detail}")
        result["recreated"].append(SERVICE)
    result["applied"] = True
    return result
