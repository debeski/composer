"""Which images a deployment watches: named on the command line, in the environment, or in the resident block of its Compose file."""

import os
import re
from pathlib import Path
from typing import List

from ..safe_files import read_stack_text

_COMPOSE_INTERPOLATION = re.compile(
    r"\$\{([A-Za-z_][A-Za-z0-9_]*)(?::?-([^}]*))?\}"
)


def _resolve_compose_value(value: str) -> str:
    """Resolve compose-style ${VAR}/${VAR:-default} interpolation against the
    environment; an unresolvable reference yields "" (never a literal '$')."""

    def substitute(match):
        return os.environ.get(match.group(1)) or (match.group(2) or "")

    resolved = _COMPOSE_INTERPOLATION.sub(substitute, str(value or "").strip())
    return "" if "$" in resolved else resolved.strip()


def _compose_check_images(compose_file: str = "") -> List[str]:
    """Discover the deployment's watched images from its own Compose file: the
    resident agent/updater/executor block records them as --check-image command
    entries and the WEB_IMAGE environment value."""
    candidates = [compose_file] if compose_file else ["compose.yml", "docker-compose.yml"]
    contents = ""
    for candidate in candidates:
        path = Path(candidate)
        if path.is_file():
            try:
                contents = read_stack_text(path)
            except OSError:
                return []
            break
    if not contents:
        return []
    from ..agent_installer import _block_bodies, _environment_value

    images = []
    bodies = _block_bodies(contents)
    for service in ("composer-agent", "composer-executor", "composer-updater"):
        body = bodies.get(service, "")
        if not body:
            continue
        images.extend(
            re.findall(
                r'(?m)^\s*-\s*--check-image\s*\n\s*-\s*"?([^\s"]+)"?\s*$', body
            )
        )
        web_image = _environment_value(body, "WEB_IMAGE")
        if web_image:
            images.append(web_image)
    return [image for image in map(_resolve_compose_value, images) if image]


def _check_update_images(args) -> List[str]:
    images = list(getattr(args, "image", None) or [])
    if not images:
        fallback = (
            os.environ.get("COMPOSER_CHECK_IMAGE")
            or os.environ.get("WEB_IMAGE")
            or ""
        )
        if fallback.strip():
            images = [fallback.strip()]
    if not images:
        images = _compose_check_images(getattr(args, "file", None) or "")
    unique = []
    for image in images:
        image = str(image or "").strip()
        if image and image not in unique:
            unique.append(image)
    return unique
