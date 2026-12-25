"""Which services of the resolved Compose config run the app, on which image, and every bind folder and named volume they mount."""

from __future__ import annotations

import json
import os
from dataclasses import dataclass
from typing import Dict, Iterator, List, Optional, Tuple

RUNTIME_ROOT = "/opt/dlux-runtime"
DOCKER_SOCKET = "/var/run/docker.sock"


@dataclass
class Target:
    label: str
    kind: str  # "bind" | "volume"
    source: str  # host path, or the Docker-level volume name
    role: str  # "data" | "logs" | "runtime"
    read_only: bool


# ── discovery ───────────────────────────────────────────────────────────────


def _mounts(spec: dict) -> Iterator[Tuple[str, str, str, bool]]:
    for entry in spec.get("volumes") or []:
        if isinstance(entry, dict):
            yield (
                str(entry.get("type") or "volume"),
                str(entry.get("source") or ""),
                str(entry.get("target") or ""),
                bool(entry.get("read_only")),
            )
            continue
        parts = str(entry).split(":")
        if len(parts) < 2:
            continue
        source, target = parts[0], parts[1]
        kind = "bind" if source.startswith((".", "/", "~")) else "volume"
        yield kind, source, target, len(parts) > 2 and "ro" in parts[2].split(",")


_APP_ROLES = ("web", "worker")


def service_image(config: dict, name: str) -> str:
    """The image ``up`` runs for service ``name``.

    A service with only a ``build`` section (development mode resets ``image:``
    and builds) has no ``image`` in the resolved config; Compose tags what it
    builds ``<project>-<service>``, so that is the image to read.
    """
    spec = (config.get("services") or {}).get(name)
    if not isinstance(spec, dict):
        return ""
    if spec.get("image"):
        return str(spec["image"])
    if spec.get("build") and config.get("name"):
        return f"{config['name']}-{name}".lower()
    return ""


def _image_key(spec) -> Optional[Tuple[str, str]]:
    """What makes two services run the same app: one image, or one build."""
    if not isinstance(spec, dict):
        return None
    if spec.get("image"):
        return ("image", str(spec["image"]))
    build = spec.get("build")
    if isinstance(build, str):
        build = {"context": build}
    if isinstance(build, dict) and build:
        return ("build", json.dumps(build, sort_keys=True, default=str))
    return None


def _app_role(config: dict) -> str:
    for name in _APP_ROLES:
        if service_image(config, name):
            return name
    return ""


def app_image(config: dict) -> str:
    role = _app_role(config)
    return service_image(config, role) if role else ""


def app_services(config: dict) -> List[str]:
    """Every service running the app: the same image as web/worker, or the same build.

    Built services get one image name each (``<project>-web``,
    ``<project>-worker``), so matching on the image name alone would leave the
    worker's mounts out in development mode.
    """
    role = _app_role(config)
    if not role:
        return []
    services = config.get("services") or {}
    key = _image_key(services.get(role))
    return sorted(
        name for name, spec in services.items()
        if key is not None and _image_key(spec) == key
    )


def _role(container_target: str) -> str:
    target = container_target.rstrip("/")
    if target == RUNTIME_ROOT:
        return "runtime"
    if os.path.basename(target) == "logs":
        return "logs"
    return "data"


def discover_targets(config: dict, project_dir: str, only: Optional[List[str]] = None) -> List[Target]:
    """Every bind source and named volume an app service (one of ``only``, when given) mounts, once each."""
    from ..dlux_runtime_access import qualified_volume_name

    project = os.path.abspath(project_dir)
    found: Dict[Tuple[str, str], Target] = {}
    for name in app_services(config):
        if only is not None and name not in only:
            continue
        spec = config["services"][name]
        for kind, source, target, read_only in _mounts(spec):
            if kind not in {"bind", "volume"} or not source or not target:
                continue
            if kind == "bind":
                source = os.path.abspath(source)
                if source in {DOCKER_SOCKET, project} or project.startswith(source.rstrip("/") + "/"):
                    continue
                relative = os.path.relpath(source, project)
                label = f"./{relative}" if not relative.startswith("..") else source
            else:
                short = source
                source = qualified_volume_name(config, short)
                label = f"volume {short}"
            key = (kind, source)
            role = _role(target)
            if key in found:
                existing = found[key]
                existing.read_only = existing.read_only and read_only
                if existing.role == "data":
                    existing.role = role
                continue
            found[key] = Target(label=label, kind=kind, source=source, role=role, read_only=read_only)
    return [found[key] for key in sorted(found)]
