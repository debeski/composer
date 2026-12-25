"""Let a stack choose the front proxies Caddy trusts (``DLUX_FRONT_PROXY``).

The generated Caddyfile keeps ``X-Forwarded-For`` from every private-range peer
(``trusted_proxies static private_ranges``). A deployment behind a front proxy
on a private address needs that to see real client addresses, but it also lets a
client on a private network that reaches Caddy directly choose the address
DjangoLux records (login lockout, audit log).

The managed form reads the range from the project's secrets file: the Caddyfile
line is ``trusted_proxies static {$DLUX_FRONT_PROXY:private_ranges}`` and compose
passes ``DLUX_FRONT_PROXY: "${DLUX_FRONT_PROXY-private_ranges}"`` to ``caddy``.
Unset, Caddy trusts every private range; empty, no proxy; otherwise only the
space-separated addresses and CIDR ranges listed (``private_ranges`` among them
if named).

``inspect`` reports the Caddyfile (``legacy``, ``managed``, ``custom``, ``none``,
``missing``), whether compose passes the variable (``passed``, ``absent``,
``custom``, ``no-service``) and the value set. ``migrate`` rewrites the legacy
line and adds the variable to the caddy service's environment, validates both
(``docker compose config``, then ``caddy validate`` with the new environment),
archives the originals under ``.xclude/composer-check/`` and recreates a running
``caddy``. A custom ``trusted_proxies`` line is never touched.
"""

from .managed_lines import (
    ABSENT, add_compose_variable, CADDY_RANGES, classify_caddyfile, COMPOSE_VALUE, compose_value, CUSTOM,
    FrontProxyError, LEGACY, MANAGED, migrate_caddyfile, MISSING, NO_SERVICE, NONE, PASSED,
)
from .proxy_setting import blocked_reason, parse_ranges, PRIVATE_RANGES, published_port, read_setting, VARIABLE
from .repair import _plan, CADDYFILE, inspect, migrate, preview

__all__ = [
    "_plan", "ABSENT", "add_compose_variable", "blocked_reason", "CADDY_RANGES", "CADDYFILE", "classify_caddyfile",
    "compose_value", "COMPOSE_VALUE", "CUSTOM", "FrontProxyError", "inspect", "LEGACY", "MANAGED", "migrate",
    "migrate_caddyfile", "MISSING", "NO_SERVICE", "NONE", "parse_ranges", "PASSED", "preview", "PRIVATE_RANGES",
    "published_port", "read_setting", "VARIABLE",
]
