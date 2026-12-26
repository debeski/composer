"""The `composer agent check` command: one check of the watched images, published for DjangoLux and printed."""

import json
import sys

from ..registry import REASON_TEXT
from . import availability
from .availability import _write_availability_payload
from .watched_images import _check_update_images


def run_agent_check(args) -> int:
    from ..agent_check_publication import deployment_publication

    try:
        publication = deployment_publication(args)
    except (RuntimeError, ValueError) as exc:
        print(f"✖ agent check: {exc}", file=sys.stderr)
        return 1
    images = publication.images if publication else _check_update_images(args)
    if not images:
        print(
            "✖ agent check: no image to check. Provide an IMAGE, set "
            "COMPOSER_CHECK_IMAGE or WEB_IMAGE, or run from a deployment "
            "whose compose file defines the composer agent.",
            file=sys.stderr,
        )
        return 2
    pinned = [image for image in images if "@" in image]
    if pinned:
        print(
            "✖ agent check requires mutable tag references, not digest-pinned "
            f"references: {', '.join(pinned)}",
            file=sys.stderr,
        )
        return 2

    payload = availability.availability_payload(images)
    output_path = getattr(args, "availability_file", None)
    publish_error = None
    try:
        if output_path:
            _write_availability_payload(output_path, payload)
        elif publication:
            publication.publish(payload)
    except (OSError, RuntimeError) as exc:
        publish_error = exc
        print(f"✖ agent check could not publish availability: {exc}", file=sys.stderr)

    if getattr(args, "json", False):
        print(json.dumps(payload, separators=(",", ":"), sort_keys=True))
    else:
        for entry in payload["images"]:
            image = entry["image"]
            remote = entry["remote_digest"]
            local = entry["local_digest"]
            if not remote:
                why = REASON_TEXT.get(entry.get("reason", ""), "")
                print(
                    f"? {image}: registry digest unavailable"
                    f"{': ' + why if why else ''} (local: {local or 'missing'})"
                )
            elif entry.get("local_unknown"):
                print(f"? {image}: the local image could not be read (registry: {remote})")
            elif entry["update_available"]:
                version = f" · version {entry['version']}" if entry.get("version") else ""
                print(
                    f"↑ {image}: update available"
                    f" ({local or 'not pulled'} → {remote}){version}"
                )
            else:
                print(f"✓ {image}: current ({remote})")

    return 1 if publish_error or any(
        not entry["remote_digest"] or entry.get("local_unknown") for entry in payload["images"]
    ) else 0
