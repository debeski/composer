"""Whether a newer image exists: the registry's digest of each watched tag against the digest of the local image, and the document that says so."""

import json
import os
import subprocess
from typing import List, Optional, Tuple

from .. import registry_login, safe_files
from ..registry import DEFAULT_VERSION_LABEL, LOGIN_REQUIRED, NOT_FOUND, remote_image_labels, tag_digest
from .release_label import _release_manifest_from_label, DEFAULT_RELEASE_MANIFEST_LABEL
from .trigger_files import _now_iso

# The stack schema the image's project files were written for (the scaffold
# Dockerfile's LABEL). DjangoLux 1.17.1+ refuses a card update that needs more
# than the deployment has; the version gate refuses the deploy too.
STACK_SCHEMA_LABEL = "org.dlux.stack-schema"


def _docker_repo_digests(image: str) -> Optional[list]:
    """`docker image inspect`'s RepoDigests for `image` (honors DOCKER_HOST).

    None when the image is not present or Docker cannot say.
    """
    try:
        proc = subprocess.run(
            ["docker", "image", "inspect", image, "--format", "{{json .RepoDigests}}"],
            capture_output=True, text=True, timeout=20,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if proc.returncode != 0:
        return None
    try:
        digests = json.loads(proc.stdout.strip() or "[]")
    except ValueError:
        return None
    return digests if isinstance(digests, list) else None


def _repo_digests(image: str) -> Optional[list]:
    """RepoDigests of the local `image`: from the executor in an executor
    deployment (the agent has no Docker API), otherwise from Docker itself."""
    from .. import executor_client

    if not executor_client.reads_via_executor():
        return _docker_repo_digests(image)
    try:
        digests = executor_client.read("image_digests", {"image": image}).get("repo_digests")
    except ValueError:
        return None
    return digests if isinstance(digests, list) else None


def _local_repo_digest(image: str) -> Optional[str]:
    """The digest the local image for `image` was pulled at (its RepoDigest).
    None if not present."""
    repo = str(image).split("@", 1)[0].rsplit(":", 1)[0]
    digests = _repo_digests(image)
    if not digests:
        return None
    for entry in digests:
        if isinstance(entry, str) and entry.startswith(f"{repo}@"):
            return entry.split("@", 1)[1]
    if isinstance(digests[0], str) and "@" in digests[0]:
        return digests[0].split("@", 1)[1]
    return None


def check_availability(images: List[str]) -> Tuple[bool, list]:
    """Compare each image's remote tag digest to its local pulled digest."""
    token = os.environ.get("COMPOSER_REGISTRY_TOKEN") or None
    version_label = os.environ.get("COMPOSER_VERSION_LABEL") or DEFAULT_VERSION_LABEL
    manifest_label = (
        os.environ.get("COMPOSER_RELEASE_MANIFEST_LABEL")
        or DEFAULT_RELEASE_MANIFEST_LABEL
    )
    results = []
    any_new = False
    for image in images:
        credentials = registry_login.credentials_for(image)
        remote, reason = tag_digest(image, token=token, credentials=credentials)
        local = _local_repo_digest(image)
        # A difference (or a remote we have never pulled) means an update exists.
        # An unreadable remote is "unknown" — never a false positive.
        new = bool(remote) and remote != local
        any_new = any_new or new
        entry = {
            "image": image,
            "remote_digest": remote,
            "local_digest": local,
            "update_available": new,
        }
        if remote is None and reason and not (
            reason in (LOGIN_REQUIRED, NOT_FOUND) and registry_login.is_bare_name(image)
        ):
            # Still "unknown"; the reason lets DjangoLux say why (a login the
            # registry needs, a refused one, an unreachable registry).
            entry["reason"] = reason
        # Best-effort image metadata. Version and project release manifest are
        # independently optional and share one config lookup. Metadata failure
        # never changes the digest-driven availability result.
        if new:
            try:
                labels = remote_image_labels(image, token=token, credentials=credentials) or {}
            except Exception:
                labels = {}
            version = str(labels.get(version_label) or "").strip()
            if version:
                entry["version"] = version
            manifest = _release_manifest_from_label(labels.get(manifest_label))
            if manifest:
                entry["manifest"] = manifest
            schema = str(labels.get(STACK_SCHEMA_LABEL) or "").strip()
            if schema.isdigit() and int(schema) > 0:
                entry["stack_schema"] = int(schema)
        results.append(entry)
    return any_new, results


def availability_payload(images: List[str]) -> dict:
    any_new, results = check_availability(images)
    return {"available": any_new, "checked_at": _now_iso(), "images": results}


def _write_availability_payload(path: str, payload: dict):
    safe_files.atomic_write_json(path, payload, sort_keys=False)


def write_availability(path: str, images: List[str]) -> dict:
    payload = availability_payload(images)
    try:
        _write_availability_payload(path, payload)
    except OSError:
        pass
    return payload
