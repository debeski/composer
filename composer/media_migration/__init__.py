"""Make a stack's stored files private (DjangoLux stack schema 4, security).

Through DjangoLux stack schema 3 the generated proxy served every ``/media/``
file straight from disk, before Django, so anyone who could reach the site could
download a stored file by its URL without signing in. DjangoLux 1.15.3 adds
``/sys/files/media-access/``; the schema 4 proxy serves only the public folders
directly and asks that endpoint before sending any other file.

``inspect`` sorts each proxy file into ``legacy`` (the generated public block,
which ``migrate`` rewrites), ``private`` (already asks the app) or ``custom``
(its own ``/media/`` rules, reported but never rewritten). ``open`` names every
other route that hands the whole media folder to anyone, in these files and in
``.proxy/sites/``, whatever its address: reported, never rewritten. ``old`` names the
nginx files of a stack from before DjangoLux 1.4.9 (`old_proxy_files`), which are
judged the same way and never rewritten. ``migrate`` validates
the rewritten config before touching anything, restamps schema 3 files to 4,
archives the originals under ``.xclude/composer-check/`` and recreates the
proxy. Callers run it only once the running DjangoLux has the endpoint
(``MEDIA_ACCESS_FLOOR``); before that every private file would be refused.

How a stored file is served matters as much as who gets it (break-it R2-001):
an uploaded page or SVG served inline runs its script as the site, with the
rights of whoever opens it. ``serving_gaps`` names the headers a proxy file
does not send on its ``/media/`` routes (``nosniff``, the sandboxing
``Content-Security-Policy``, ``Content-Disposition: attachment`` for active
types) and the maintenance page's ``Content-Security-Policy`` (R2-022).
``harden`` adds them to the generated shape in place, schema unchanged, and
``migrate`` applies it together with the schema 3 rewrite. Both need no
particular DjangoLux.
"""

from .access_rules import classify, CUSTOM, LEGACY, migrate_caddyfile, migrate_nginx, open_routes, PRIVATE
from .generated_routes import (
    _NGINX_HEADER_LINES, ACCESS_URI, caddy_media_blocks, caddy_media_snippet, CADDY_SNIPPET, DISPOSITION,
    MAINTENANCE_GAP, MEDIA_ACCESS_FLOOR, MEDIA_CSP_HEADER, nginx_media_blocks, nginx_media_maps, NOSNIFF,
)
from .own_routes import own_routes
from .project_state import (
    _proxy_files, by_hand_reason, CADDYFILE, describe_open, describe_own, inspect, NGINX_TEMPLATE, old_proxy_way_out,
)
from .proxy_blocks import _block
from .proxy_update import apply_proxy_updates
from .repair import _plan, migrate, preview
from .serving_headers import harden, serving_gaps

__all__ = [
    "_block", "_NGINX_HEADER_LINES", "_plan", "_proxy_files", "ACCESS_URI", "apply_proxy_updates", "by_hand_reason",
    "caddy_media_blocks", "caddy_media_snippet", "CADDY_SNIPPET", "CADDYFILE", "classify", "CUSTOM", "describe_open",
    "describe_own", "DISPOSITION", "harden", "inspect", "LEGACY", "MAINTENANCE_GAP", "MEDIA_ACCESS_FLOOR",
    "MEDIA_CSP_HEADER", "migrate", "migrate_caddyfile", "migrate_nginx", "nginx_media_blocks", "nginx_media_maps",
    "NGINX_TEMPLATE", "NOSNIFF", "old_proxy_way_out", "open_routes", "own_routes", "preview", "PRIVATE", "serving_gaps",
]
