"""Minimal OCI/Docker registry v2 client — just enough to read the current
digest of a tag without pulling the image.

Used by `composer agent watch` to detect that a new application image has been
published (remote tag digest != the locally-pulled digest) and publish that
availability for another process (e.g. dlux) to surface as "update available".

Supports the standard Bearer token challenge flow, so it works with Docker Hub
and most registries, and a registry that asks for Basic auth itself. A private
repository is read with a login (``registry_login``: sent to the token realm the
registry names, or to a Basic-auth registry, over https only) or a static bearer
token (``COMPOSER_REGISTRY_TOKEN``). Any failure returns ``None`` (treated as
"unknown", never a false positive) with a reason the caller may report.
"""

from .image_reads import (
    DEFAULT_VERSION_LABEL, DOCKER_HUB_REGISTRY, parse_image_ref, remote_image_labels, remote_image_version, tag_digest,
)
from .registry_http import (
    _bearer_token, _fetch_bytes, _open, CERTIFICATE, Credentials, FAILED, LOGIN_REFUSED, LOGIN_REQUIRED, NOT_FOUND,
    REASON_TEXT, UNREACHABLE,
)

__all__ = [
    "_bearer_token", "_fetch_bytes", "_open", "CERTIFICATE", "Credentials", "DEFAULT_VERSION_LABEL",
    "DOCKER_HUB_REGISTRY", "FAILED", "LOGIN_REFUSED", "LOGIN_REQUIRED", "NOT_FOUND", "parse_image_ref", "REASON_TEXT",
    "remote_image_labels", "remote_image_version", "tag_digest", "UNREACHABLE",
]
