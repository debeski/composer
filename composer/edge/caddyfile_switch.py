"""The dlux_https_* snippets in the Caddyfile: recognising the generated global block and putting the switch in its place."""

from __future__ import annotations

import re
from typing import Optional, Tuple

from .. import front_proxy
from .caddy_service import _live, EdgeError

SNIPPETS = ("dlux_https_off", "dlux_https_on", "dlux_https_internal")
SITES_IMPORT = "import sites/*.caddy"
_IMPORT = re.compile(r"^[ \t]*import dlux_https_\{\$CADDY_HTTPS:off\}[ \t]*$", re.M)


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
    from ..media_migration import _block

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
