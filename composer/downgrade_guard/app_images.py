"""The app image this run would start, and the labels, identity and versions of it and of the app containers that ran."""

import json
from typing import Dict, List, Optional, Tuple

from ..service_selection import scoped_service_list
from .deploy_record import repo_digest_for
from .release_versions import label_versions, newest

#: Docker's ``State.StartedAt`` of a container that never started (Go's zero time).
NEVER_STARTED = "0001-01-01"


class AppImagesMixin:
    """Reads the target app image and the images already deployed."""

    def app_image_target(self) -> Tuple[str, List[str]]:
        """``(image, services)`` for the app image this run would (re)create."""
        from ..app_permissions import app_image, app_services

        config = self.compose_config_json() or {}
        image = app_image(config)
        services = app_services(config)
        scoped = scoped_service_list(getattr(self, "up_service", None))
        if scoped:
            services = [service for service in services if service in scoped]
        excluded = set(getattr(self, "exclude_services", []) or [])
        services = [service for service in services if service not in excluded]
        return (image, services) if image and services else ("", [])

    def image_labels(self, image: str) -> Optional[Dict[str, str]]:
        """The local image's labels, or None when it is not present."""
        ok, out, _ = self.run_command(
            ["docker", "image", "inspect", image, "--format", "{{json .Config.Labels}}"],
            timeout=15,
        )
        if not ok:
            return None
        try:
            labels = json.loads((out or "").strip() or "null")
        except ValueError:
            return {}
        return labels if isinstance(labels, dict) else {}

    def deployed_image_identity(self, image: str) -> Dict[str, str]:
        """``repo_digest`` and ``image_id`` of the local ``image`` that ``up`` just used."""
        ok, out, _ = self.run_command(
            ["docker", "image", "inspect", image, "--format", "{{json .Id}} {{json .RepoDigests}}"],
            timeout=15,
        )
        if not ok:
            return {}
        try:
            image_id, _, digests = (out or "").strip().partition(" ")
            image_id, digests = json.loads(image_id or "null"), json.loads(digests or "null")
        except ValueError:
            return {}
        identity = {"image_id": str(image_id or "")}
        identity["repo_digest"] = repo_digest_for(image, digests if isinstance(digests, list) else [])
        return {key: value for key, value in identity.items() if value}

    def deployed_app_versions(self, services: List[str]) -> Dict[str, str]:
        """Newest versions labelled on the containers of ``services`` that have run.

        A container that was created but never started (a raw ``docker compose
        create``) ran no migrator, so it says nothing about the database.
        """
        ok, entries, _ = self.get_compose_ps_entries(include_all=True)
        if not ok:
            return {}
        ids = [
            str(entry.get("ID") or "").strip()
            for entry in entries
            if entry.get("Service") in services and str(entry.get("ID") or "").strip()
        ]
        found: Dict[str, str] = {}
        for container_id in ids:
            ok, out, _ = self.run_command(
                ["docker", "container", "inspect", container_id, "--format",
                 "{{json .State.StartedAt}} {{json .Config.Labels}}"],
                timeout=15,
            )
            if not ok:
                continue
            started, _, labels = (out or "").strip().partition(" ")
            try:
                started, labels = json.loads(started or "null"), json.loads(labels or "null")
            except ValueError:
                continue
            if not str(started or "").strip() or str(started).startswith(NEVER_STARTED):
                continue
            if isinstance(labels, dict):
                found = newest(found, label_versions(labels))
        return found

    def target_app_versions(self, image: str, services: List[str]) -> Optional[Dict[str, str]]:
        labels = self.image_labels(image)
        if labels is None and services:
            # Not pulled yet: `up` would fetch it, so fetch it first to read it.
            self.run_docker_compose(["pull", "--quiet", services[0]], timeout=900)
            labels = self.image_labels(image)
        if labels is None:
            return None
        return label_versions(labels)

    def deployed_app_images(self, services: List[str]) -> List[str]:
        """Image IDs of the app containers of ``services`` (any state)."""
        ok, entries, _ = self.get_compose_ps_entries(include_all=True)
        images: List[str] = []
        for entry in entries if ok else []:
            container = str(entry.get("ID") or "").strip()
            if entry.get("Service") not in services or not container:
                continue
            found, out, _ = self.run_command(["docker", "inspect", "--format", "{{.Image}}", container], timeout=15)
            image = (out or "").strip() if found else ""
            if image and image not in images:
                images.append(image)
        return images

    def _image_id(self, image: str) -> str:
        ok, out, _ = self.run_command(["docker", "image", "inspect", "--format", "{{.Id}}", image], timeout=15)
        return (out or "").strip() if ok else ""
