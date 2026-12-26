"""The /media/ routes, headers and maps as DjangoLux's scaffold proxies carry them, with the names and values of that agreement. Text only: nothing here reads a project."""

from __future__ import annotations

from typing import Sequence

MEDIA_FOLDER = "/app/media"

#: The first DjangoLux that answers ``/sys/files/media-access/``.
MEDIA_ACCESS_FLOOR = (1, 15, 3)
ACCESS_URI = "/sys/files/media-access/"
LEGACY_SCHEMA = 3
TARGET_SCHEMA = 4

#: Must match DjangoLux's ``dlux.files.media.PUBLIC_MEDIA`` and its scaffold proxies.
PUBLIC_MEDIA = ("public/", "dlux/branding/", "dlux/assets/image/", "dlux/assets/font/")

#: The headers DjangoLux's scaffold proxies send on every ``/media/`` file.
MEDIA_CSP = "default-src 'none'; sandbox"
#: Types a browser shows inline without running them (previews, the PDF viewer).
INLINE_MEDIA = ("avif", "bmp", "gif", "ico", "jpeg", "jpg", "pdf", "png", "webp")
NOSNIFF, MEDIA_CSP_HEADER, DISPOSITION = "X-Content-Type-Options", "Content-Security-Policy", "Content-Disposition"
MEDIA_HEADERS = (NOSNIFF, MEDIA_CSP_HEADER, DISPOSITION)
MAINTENANCE_GAP = "the maintenance page's Content-Security-Policy"
CADDY_SNIPPET = "dlux_media_headers"


def _indent(lines: Sequence[str], indent: str) -> str:
    return "".join(f"{indent}{line}\n" if line else "\n" for line in lines)


_NGINX_HEADER_LINES = (
    '    add_header X-Content-Type-Options "nosniff";',
    "    add_header Content-Security-Policy $dlux_media_csp;",
    "    add_header Content-Disposition $dlux_media_disposition;",
)


def caddy_media_snippet() -> str:
    """The top-level ``dlux_media_headers`` snippet both ``/media/`` routes import; the scaffold carries the same."""
    inline = " ".join(f"*.{suffix}" for suffix in INLINE_MEDIA)
    return "\n".join([
        "# How every stored file under /media/ is served, public or private: the",
        "# browser never sniffs a type (nosniff), and a file it would run as a page",
        "# (HTML, SVG, XML, JavaScript, anything not listed below) opens as a download",
        "# in a sandbox with no script and no requests (Content-Security-Policy), so an",
        "# upload cannot act on this site with the rights of whoever opens it. Raster",
        "# images and PDF stay inline for previews and the PDF viewer; a PDF has no",
        "# sandbox, which would stop the browser's PDF viewer. <img>, fetch() and",
        "# @font-face loads ignore Content-Disposition. Composer's stored-files check",
        f"# looks for this snippet by name: keep {CADDY_SNIPPET}.",
        "# (nginx: the $dlux_media_csp and $dlux_media_disposition maps)",
        f"({CADDY_SNIPPET}) {{",
        "\t@dlux_media_sandboxed not path *.pdf",
        f"\t@dlux_media_download not path {inline}",
        '\theader X-Content-Type-Options "nosniff"',
        f'\theader @dlux_media_sandboxed Content-Security-Policy "{MEDIA_CSP}"',
        '\theader @dlux_media_download Content-Disposition "attachment"',
        "}",
        "",
    ])


def nginx_media_maps() -> str:
    """The http-level maps behind the nginx ``/media/`` headers; the scaffold carries the same."""
    inline = "|".join(sorted({"jpe?g" if suffix in ("jpg", "jpeg") else suffix for suffix in INLINE_MEDIA}))
    return "\n".join([
        "# How every stored file under /media/ is served, public or private, the nginx",
        "# form of the Caddyfile's dlux_media_headers snippet: the browser never sniffs",
        "# a type (nosniff), and a file it would run as a page (HTML, SVG, XML,",
        "# JavaScript, anything not listed below) opens as a download in a sandbox with",
        "# no script and no requests (Content-Security-Policy), so an upload cannot act",
        "# on this site with the rights of whoever opens it. Raster images and PDF stay",
        "# inline for previews and the PDF viewer; a PDF has no sandbox, which would",
        "# stop the browser's PDF viewer. An empty value sends no header. Composer's",
        "# stored-files check looks for these maps by name: keep them.",
        "map $uri $dlux_media_csp {",
        f'    default     "{MEDIA_CSP}";',
        '    "~*\\.pdf$"  "";',
        "}",
        "",
        "map $uri $dlux_media_disposition {",
        '    default                                         "attachment";',
        f'    "~*\\.(?:{inline})$"  "";',
        "}",
        "",
    ])


def caddy_media_blocks(indent: str, upstream: str = "web:8000") -> str:
    """The schema 4 ``/media/`` routes; DjangoLux's scaffold Caddyfile carries the same."""
    public = " ".join(f"/media/{prefix}*" for prefix in PUBLIC_MEDIA)
    lines = [
        "# Public media: branding, managed images and fonts, and the project's",
        "# public/ folder, served to anyone. Keep in step with",
        "# dlux.files.media.PUBLIC_MEDIA.",
        "# (nginx: location ^~ /media/public/ … { root /app; })",
        f"@public_media path {public}",
        "handle @public_media {",
        "\turi strip_prefix /media",
        "\troot * /app/media",
        f"\timport {CADDY_SNIPPET}",
        "\tfile_server",
        "}",
        "",
        "# Every other stored file is private: the app decides who gets it",
        "# (signed in, and a registered document file only to users who may view",
        "# its document) before the file server sends a byte. Projects add public",
        "# folders with DLUX_PUBLIC_MEDIA and app-only ones with DLUX_APP_ONLY_MEDIA.",
        "# (nginx: location /media/ { auth_request /_dlux_media_access; root /app; })",
        "handle /media/* {",
        "\troute {",
        f"\t\tforward_auth {upstream} {{",
        f"\t\t\turi {ACCESS_URI}",
        "\t\t}",
        "\t\turi strip_prefix /media",
        "\t\troot * /app/media",
        '\t\theader Cache-Control "private, no-cache"',
        f"\t\timport {CADDY_SNIPPET}",
        "\t\tfile_server",
        "\t}",
        "}",
    ]
    return _indent(lines, indent)


def nginx_media_blocks(indent: str, upstream: str = "$web_upstream") -> str:
    """The schema 4 ``/media/`` locations; DjangoLux's scaffold nginx template carries the same."""
    lines = [
        "# Public media (branding, managed images and fonts, the project's public/",
        "# folder). Keep in step with dlux.files.media.PUBLIC_MEDIA.",
        *(line for prefix in PUBLIC_MEDIA
          for line in (f"location ^~ /media/{prefix} {{", "    root /app;", *_NGINX_HEADER_LINES, "}")),
        "",
        "# Every other stored file is private: the app decides who gets it before",
        "# nginx sends it (403 when refused).",
        "location /media/ {",
        "    auth_request /_dlux_media_access;",
        "    root /app;",
        '    add_header Cache-Control "private, no-cache";',
        *_NGINX_HEADER_LINES,
        "}",
        "",
        "location = /_dlux_media_access {",
        "    internal;",
        f"    proxy_pass http://{upstream}{ACCESS_URI};",
        "    proxy_pass_request_body off;",
        '    proxy_set_header Content-Length "";',
        "    proxy_set_header Host $host;",
        "    # Always set here, so a client cannot supply its own.",
        "    proxy_set_header X-Forwarded-Uri $request_uri;",
        "    proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;",
        "    proxy_set_header X-Forwarded-Proto $forwarded_proto;",
        "}",
    ]
    return _indent(lines, indent)
