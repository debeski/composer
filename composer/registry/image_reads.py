"""What a published image reference says: its parts, its labels, its version and the digest its tag points at."""

import json
from typing import Dict, Optional, Tuple

from .registry_http import _fetch_bytes, _get, Credentials, FAILED

DOCKER_HUB_REGISTRY = "registry-1.docker.io"

# Accept both OCI and Docker manifest (and index/list) media types so the
# registry returns the tag's canonical digest in Docker-Content-Digest.
_MANIFEST_ACCEPT = ", ".join([
    "application/vnd.oci.image.index.v1+json",
    "application/vnd.docker.distribution.manifest.list.v2+json",
    "application/vnd.oci.image.manifest.v1+json",
    "application/vnd.docker.distribution.manifest.v2+json",
])

# Single-arch image manifest (used when descending from a multi-arch index) and
# the image config blob (which carries the labels we read the version from).
_IMAGE_MANIFEST_ACCEPT = ", ".join([
    "application/vnd.oci.image.manifest.v1+json",
    "application/vnd.docker.distribution.manifest.v2+json",
])
_CONFIG_ACCEPT = ", ".join([
    "application/vnd.oci.image.config.v1+json",
    "application/vnd.docker.container.image.v1+json",
    "application/json",
])

# Default OCI label GitHub Actions' docker/metadata-action stamps with the
# release version. Override with COMPOSER_VERSION_LABEL for a custom label.
DEFAULT_VERSION_LABEL = "org.opencontainers.image.version"


def parse_image_ref(ref: str) -> Tuple[str, str, str]:
    """Split an image reference into (registry, repository, tag).

    Defaults to Docker Hub, prefixing single-name repos with ``library/``.
    Any ``@digest`` suffix is stripped.
    """
    ref = str(ref or "").split("@", 1)[0]
    registry = DOCKER_HUB_REGISTRY
    remainder = ref
    if "/" in ref:
        first, rest = ref.split("/", 1)
        if "." in first or ":" in first or first == "localhost":
            registry, remainder = first, rest
    last = remainder.rsplit("/", 1)[-1]
    if ":" in last:
        repo, tag = remainder.rsplit(":", 1)
    else:
        repo, tag = remainder, "latest"
    if registry == DOCKER_HUB_REGISTRY and "/" not in repo:
        repo = f"library/{repo}"
    return registry, repo, tag


def _digest(response) -> Optional[str]:
    return response.headers.get("Docker-Content-Digest")


def remote_image_labels(
    ref: str,
    *,
    token: Optional[str] = None,
    credentials: Optional[Credentials] = None,
    timeout: float = 15,
) -> Optional[Dict[str, object]]:
    """Best-effort remote image labels without pulling the image.

    Reads the tag manifest, descends into a concrete manifest for multi-arch
    indexes, and fetches the image config blob. Returns ``None`` when metadata
    cannot be read and an empty dict when the config contains no labels. Never
    raises, so digest-based availability remains independent of metadata.
    """
    try:
        registry, repo, tag = parse_image_ref(ref)
        base = f"https://{registry}/v2/{repo}"

        def fetch(url: str, accept: str, follow: bool = False) -> Optional[bytes]:
            return _fetch_bytes(url, accept, token, timeout, credentials=credentials, follow=follow)

        raw = fetch(f"{base}/manifests/{tag}", _MANIFEST_ACCEPT)
        if not raw:
            return None
        manifest = json.loads(raw.decode("utf-8"))
        # Multi-arch index/list: descend into the first concrete image manifest.
        media = str(manifest.get("mediaType") or "")
        if "index" in media or "manifest.list" in media or (
            "manifests" in manifest and "config" not in manifest
        ):
            child = next(
                (m for m in (manifest.get("manifests") or [])
                 if isinstance(m, dict) and m.get("digest")),
                None,
            )
            if not child:
                return None
            raw = fetch(f"{base}/manifests/{child['digest']}", _IMAGE_MANIFEST_ACCEPT)
            if not raw:
                return None
            manifest = json.loads(raw.decode("utf-8"))
        config_digest = (manifest.get("config") or {}).get("digest")
        if not config_digest:
            return None
        raw = fetch(f"{base}/blobs/{config_digest}", _CONFIG_ACCEPT, follow=True)
        if not raw:
            return None
        blob = json.loads(raw.decode("utf-8"))
        labels = {}
        for key in ("config", "container_config"):
            section = blob.get(key)
            if isinstance(section, dict) and isinstance(section.get("Labels"), dict):
                labels.update(section["Labels"])
        return labels
    except Exception:
        return None


def remote_image_version(
    ref: str,
    *,
    token: Optional[str] = None,
    credentials: Optional[Credentials] = None,
    timeout: float = 15,
    label: Optional[str] = None,
) -> Optional[str]:
    """Best-effort version from an OCI image label, or ``None``.

    Kept as a small public wrapper for existing callers. Availability checks
    use ``remote_image_labels`` directly so version and release-manifest
    metadata share one registry config lookup.
    """
    labels = remote_image_labels(ref, token=token, credentials=credentials, timeout=timeout)
    version = str((labels or {}).get(label or DEFAULT_VERSION_LABEL) or "").strip()
    return version or None


def tag_digest(
    ref: str,
    *,
    token: Optional[str] = None,
    credentials: Optional[Credentials] = None,
    timeout: float = 15,
) -> Tuple[Optional[str], str]:
    """The registry's current digest (``sha256:...``) for the tag and ``""``, or
    ``None`` and the reason it could not be read. Never raises."""
    try:
        registry, repo, tag = parse_image_ref(ref)
    except Exception:
        return None, FAILED
    return _get(
        f"https://{registry}/v2/{repo}/manifests/{tag}",
        _MANIFEST_ACCEPT,
        token,
        timeout,
        credentials=credentials,
        read=_digest,
    )


def remote_tag_digest(
    ref: str,
    *,
    token: Optional[str] = None,
    credentials: Optional[Credentials] = None,
    timeout: float = 15,
) -> Optional[str]:
    """Return the registry's current digest (``sha256:...``) for the tag, or
    None if it can't be determined. Never raises."""
    return tag_digest(ref, token=token, credentials=credentials, timeout=timeout)[0]
