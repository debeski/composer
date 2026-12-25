"""The generated Compose block of composer-executor and composer-agent, and the networks, image and version label it takes over from the project."""

import re
from typing import Any, Dict

from .compose_blocks import (
    _block_bodies, _declared_networks, _environment_value, _service_networks, AgentInstallError, COMPOSER_AGENT_END,
    COMPOSER_AGENT_START,
)

# Hardened-topology socket wiring (dedicated shared volume, not a dlux_runtime subpath).
COMPOSER_EXEC_SOCKET_DIR = "/run/composer-exec"
COMPOSER_EXEC_SOCKET_PATH = "/run/composer-exec/composer-exec.sock"
COMPOSER_EXEC_SOCKET_VOLUME = "composer_exec_sock"
# Lets the deploying role read the project's 0600 .secrets/.env. DAC_OVERRIDE is
# in Docker's default set; DAC_READ_SEARCH is not, because it also unlocks
# open_by_handle_at, which walks out of any bind mount onto the host filesystem.
DEPLOYER_READ_CAP = "DAC_OVERRIDE"
# `ocr` (DjangoLux 1.15 OCR) is also startable/stoppable from the Operations panel.
# `worker` runs DjangoLux's tasks from stack schema 5; `celery` is project-only there.
SAFE_RESTART_CANDIDATES = ("web", "worker", "celery", "smtp-relay", "caddy", "nginx", "ocr")
PROTECTED_SERVICE_NAMES = (
    "db",
    "database",
    "postgres",
    "postgresql",
    "redis",
    "backup",
    "db-backup",
    "db_backup",
    "pgadmin",
)


def _legacy_topology(block: str, project_slug: str) -> Dict[str, Any]:
    """Carry the replaced updater's networks, version label, and image forward.

    Projects generated before the DjangoLux 1.5 scaffold name their networks
    `egress`/`docker_proxy` and stamp a deployment-specific version label, so
    deriving either from the project slug emits references the project never
    declares.
    """
    bodies = _block_bodies(block)
    updater = bodies.get("composer-updater", "")
    proxy = bodies.get("docker-socket-proxy", "")
    return {
        "executor_networks": _service_networks(proxy),
        "agent_networks": _service_networks(updater),
        "version_label": _environment_value(updater, "COMPOSER_VERSION_LABEL")
        or f"org.{project_slug}.dlux_baked_version",
        "web_image": _environment_value(updater, "WEB_IMAGE")
        or f"${{WEB_IMAGE:-{project_slug.lower()}:latest}}",
    }


def _current_agent_topology(block: str, project_slug: str) -> Dict[str, Any]:
    """Carry the current agent block's networks, version label, and image into
    the hardened topology, so the migration never invents undeclared references."""
    bodies = _block_bodies(block)
    agent = bodies.get("composer-agent", "")
    proxy = bodies.get("docker-socket-proxy", "")
    return {
        "executor_networks": _service_networks(proxy),
        "agent_networks": _service_networks(agent),
        "version_label": _environment_value(agent, "COMPOSER_VERSION_LABEL")
        or f"org.{project_slug}.dlux_baked_version",
        "web_image": _environment_value(agent, "WEB_IMAGE")
        or f"${{WEB_IMAGE:-{project_slug.lower()}:latest}}",
    }


def _networks_block(names: list[str]) -> str:
    if not names:
        return ""
    entries = "\n".join(f"      - {name}" for name in names)
    return f"\n    networks:\n{entries}"


def _hardened_stack(project_slug: str, services: set[str], topology: Dict[str, Any]) -> str:
    """The hardened topology block: a composer-executor holding the real
    docker.sock (the sole Docker authority), and a composer-agent with no Docker
    API at all, which asks the executor for its few reads and for every write over
    the shared unix socket.
    """
    restart_services = [name for name in SAFE_RESTART_CANDIDATES if name in services]
    excluded_services = ["composer-agent", "composer-executor"]
    excluded_services.extend(name for name in PROTECTED_SERVICE_NAMES if name in services)
    restart_value = ",".join(restart_services)
    exclusion_value = ",".join(excluded_services)
    image = topology["web_image"]
    version_label = topology["version_label"]
    executor_networks = _networks_block(topology["executor_networks"])
    agent_networks = _networks_block(topology["agent_networks"])
    return f'''{COMPOSER_AGENT_START}
  composer-executor:
    image: debeski/composer:latest
    restart: unless-stopped
    labels:
      org.dlux.restart: "protected"
    security_opt:
      - no-new-privileges:true
    cap_drop:
      - ALL
    # Lets this UID-0 process read the project's 0600 .secrets/.env to deploy;
    # the project mount is read-only, so it gains no write there.
    cap_add:
      - {DEPLOYER_READ_CAP}
    working_dir: "${{PWD}}"
    command:
      - executor
      - run
      - --socket
      - {COMPOSER_EXEC_SOCKET_PATH}
      - --trigger-file
      - /opt/dlux-runtime/state/image-update-request.json
      - --status-file
      - /opt/dlux-runtime/state/deploy-status.json
      - --interval
      - "2"
    environment:
      WEB_IMAGE: "{image}"
      COMPOSER_REGISTRY_USERNAME: "${{COMPOSER_REGISTRY_USERNAME:-}}"
      COMPOSER_REGISTRY_PASSWORD: "${{COMPOSER_REGISTRY_PASSWORD:-}}"
      COMPOSER_REGISTRY_HOST: "${{COMPOSER_REGISTRY_HOST:-}}"
      DLUX_UPDATE_POLICY: "${{DLUX_UPDATE_POLICY:-all}}"
      COMPOSER_EXECUTOR_SOCKET: "{COMPOSER_EXEC_SOCKET_PATH}"
      COMPOSER_VERSION_LABEL: "{version_label}"
      COMPOSER_RELEASE_MANIFEST_LABEL: "org.dlux.project.release-manifest"
      COMPOSER_ACTIVE_VERSION_FILE: "/opt/dlux-runtime/state/active.json"
      COMPOSER_ACTIVE_VERSION_KEY: "version"
      COMPOSER_STATUS_FILE: "/opt/dlux-runtime/state/deploy-status.json"
      COMPOSER_WATCH_SELF_SERVICE: "composer-executor"
      COMPOSER_EXCLUDE_SERVICES: "{exclusion_value}"
      COMPOSER_AGENT_RESTART_SERVICES: "{restart_value}"
    volumes:
      - "${{PWD}}:${{PWD}}:ro"
      - dlux_runtime:/opt/dlux-runtime:rw
      - {COMPOSER_EXEC_SOCKET_VOLUME}:{COMPOSER_EXEC_SOCKET_DIR}:rw
      - /var/run/docker.sock:/var/run/docker.sock:rw{executor_networks}

  composer-agent:
    image: debeski/composer:latest
    restart: unless-stopped
    labels:
      org.dlux.restart: "protected"
    security_opt:
      - no-new-privileges:true
    cap_drop:
      - ALL
    working_dir: "${{PWD}}"
    command:
      - agent
      - run
      - --trigger-file
      - /opt/dlux-runtime/state/image-update-request.json
      - --status-file
      - /opt/dlux-runtime/state/deploy-status.json
      - --bridge-dir
      - /opt/dlux-runtime/state/agent
      - --interval
      - "2"
      - --check-image
      - {image}
      - --availability-file
      - /opt/dlux-runtime/state/image-available.json
      - --check-interval
      - "900"
    environment:
      WEB_IMAGE: "{image}"
      COMPOSER_REGISTRY_USERNAME: "${{COMPOSER_REGISTRY_USERNAME:-}}"
      COMPOSER_REGISTRY_PASSWORD: "${{COMPOSER_REGISTRY_PASSWORD:-}}"
      COMPOSER_REGISTRY_HOST: "${{COMPOSER_REGISTRY_HOST:-}}"
      DLUX_UPDATE_POLICY: "${{DLUX_UPDATE_POLICY:-all}}"
      COMPOSER_CONTROL_URL: "${{COMPOSER_CONTROL_URL:-}}"
      COMPOSER_ENROLLMENT_TOKEN: "${{COMPOSER_ENROLLMENT_TOKEN:-}}"
      COMPOSER_AGENT_STATE_DIR: "/var/lib/composer-agent"
      COMPOSER_EXECUTOR_SOCKET: "{COMPOSER_EXEC_SOCKET_PATH}"
      COMPOSER_VERSION_LABEL: "{version_label}"
      COMPOSER_RELEASE_MANIFEST_LABEL: "org.dlux.project.release-manifest"
      COMPOSER_ACTIVE_VERSION_FILE: "/opt/dlux-runtime/state/active.json"
      COMPOSER_ACTIVE_VERSION_KEY: "version"
      COMPOSER_STATUS_FILE: "/opt/dlux-runtime/state/deploy-status.json"
      COMPOSER_WATCH_SELF_SERVICE: "composer-agent"
      COMPOSER_EXCLUDE_SERVICES: "{exclusion_value}"
      COMPOSER_AGENT_RESTART_SERVICES: "{restart_value}"
    volumes:
      - "${{PWD}}:${{PWD}}:ro"
      - dlux_runtime:/opt/dlux-runtime:rw
      - composer_agent_state:/var/lib/composer-agent:rw
      - {COMPOSER_EXEC_SOCKET_VOLUME}:{COMPOSER_EXEC_SOCKET_DIR}:rw
    depends_on:
      composer-executor:
        condition: service_started{agent_networks}
{COMPOSER_AGENT_END}'''


def _fresh_topology(contents: str, project_slug: str) -> Dict[str, Any]:
    """Derive the install topology from the project's own `web` service.

    A stack that never had Composer has no block to carry settings forward from,
    so the image and label come from `web` — the service that actually runs the
    project image — rather than being guessed from the slug.
    """
    match = re.search(r"(?ms)^services:\s*\n(.*?)(?=^volumes:\s*$|^networks:\s*$|\Z)", contents)
    if not match:
        raise AgentInstallError("Could not find a standard top-level Compose services block.")
    web = _block_bodies(match.group(1)).get("web", "")
    if not web:
        raise AgentInstallError(
            "No 'web' service found; Composer cannot derive the project image to watch."
        )
    image_match = re.search(r"(?m)^    image:[ \t]*(\S.*?)[ \t]*$", web)
    if not image_match:
        raise AgentInstallError("The 'web' service declares no image for Composer to watch.")
    declared = _declared_networks(contents)
    # Mirror the generated scaffold: the executor sits on an isolated
    # docker_proxy network, the agent adds egress for the control plane. A project
    # without an `egress` network keeps docker_proxy non-internal instead, so the
    # agent does not lose outbound access (see install_composer_stack).
    agent_networks = ["docker_proxy"]
    if "egress" in declared:
        agent_networks = ["egress", "docker_proxy"]
    return {
        "executor_networks": ["docker_proxy"],
        "agent_networks": agent_networks,
        "version_label": f"org.{project_slug}.dlux_baked_version",
        "web_image": image_match.group(1),
    }
