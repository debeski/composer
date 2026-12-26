"""The project release manifest an image carries in a label, reduced to the few bounded fields DjangoLux shows."""

import base64
import binascii
import json
from typing import Optional

DEFAULT_RELEASE_MANIFEST_LABEL = "org.dlux.project.release-manifest"
_MAX_MANIFEST_LABEL_BYTES = 16384
_MAX_ENCODED_MANIFEST_LABEL_BYTES = 24576


def _release_manifest_from_label(value) -> Optional[dict]:
    """Normalize optional project release metadata from an image label.

    A missing, malformed, unsupported, or empty manifest is simply absent from
    availability output. The digest signal and optional version label remain
    independent.
    """
    if not isinstance(value, str) or not value.strip():
        return None
    encoded_value = value.strip()
    if len(encoded_value.encode("utf-8")) > _MAX_ENCODED_MANIFEST_LABEL_BYTES:
        return None
    if encoded_value.startswith("base64:"):
        payload = encoded_value.removeprefix("base64:").strip()
        if not payload:
            return None
        try:
            padding = "=" * (-len(payload) % 4)
            raw = base64.b64decode(
                payload + padding,
                altchars=b"-_",
                validate=True,
            )
            if len(raw) > _MAX_MANIFEST_LABEL_BYTES:
                return None
            encoded_value = raw.decode("utf-8")
        except (binascii.Error, UnicodeDecodeError, ValueError):
            return None
    elif len(encoded_value.encode("utf-8")) > _MAX_MANIFEST_LABEL_BYTES:
        return None
    try:
        source = json.loads(encoded_value)
    except (TypeError, ValueError):
        return None
    schema_version = source.get("schema_version", 1) if isinstance(source, dict) else None
    if (
        not isinstance(source, dict)
        or isinstance(schema_version, bool)
        or schema_version not in (1, "1")
    ):
        return None

    manifest = {"schema_version": 1}
    version = source.get("version")
    if isinstance(version, str) and version.strip():
        manifest["version"] = version.strip()[:64]
    baked_dlux_version = source.get("baked_dlux_version")
    if isinstance(baked_dlux_version, str) and baked_dlux_version.strip():
        manifest["baked_dlux_version"] = baked_dlux_version.strip()[:32]
    summary = source.get("summary")
    if isinstance(summary, str) and summary.strip():
        manifest["summary"] = summary.strip()[:1000]
    highlights = source.get("highlights")
    if isinstance(highlights, list):
        clean_highlights = []
        for item in highlights[:8]:
            if isinstance(item, str) and item.strip():
                clean_highlights.append(item.strip()[:160])
        if clean_highlights:
            manifest["highlights"] = clean_highlights
    release_url = source.get("release_url")
    if isinstance(release_url, str):
        release_url = release_url.strip()
        if release_url.startswith("https://"):
            manifest["release_url"] = release_url[:2048]
    return manifest if len(manifest) > 1 else None
