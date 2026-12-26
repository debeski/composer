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

from .caddy_service import EdgeError, migrate_compose, PORT_80, PORTS_443, SITES_MOUNT, unbound_ports
from .caddyfile_switch import caddy_switch, classify_caddyfile, migrate_caddyfile
from .https_choice import BIND, HTTPS, read
from .repair import inspect, migrate, SITES

__all__ = [
    "BIND", "caddy_switch", "classify_caddyfile", "EdgeError", "HTTPS", "inspect", "migrate", "migrate_caddyfile",
    "migrate_compose", "PORT_80", "PORTS_443", "read", "SITES", "SITES_MOUNT", "unbound_ports",
]
