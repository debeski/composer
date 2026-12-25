"""CADDY_HTTPS and CADDY_BIND as the secrets file sets them, and what is wrong with a value Caddy or Docker cannot use."""

from __future__ import annotations

import ipaddress
import re
from typing import Any, Dict, List, Mapping

from ..env_file import is_quoted

HTTPS, BIND, EMAIL, SITE = "CADDY_HTTPS", "CADDY_BIND", "CADDY_ACME_EMAIL", "CADDY_SITE_ADDRESS"
OFF, ON, INTERNAL = "off", "on", "internal"
MODES = (OFF, ON, INTERNAL)
_HOST = re.compile(r"(?=.{1,253}$)(\*\.)?([a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z0-9-]{2,63}", re.I)

_SHORT_HOST = re.compile(r"[a-z]([a-z0-9-]{0,61}[a-z0-9])?", re.I)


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
