import difflib
import json
import re
import shutil
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional

from . import safe_files
from .constants import DEFAULT_MIGRATOR_COMMAND, POST_START_LABEL
from .registry_login import KEYS as REGISTRY_LOGIN_KEYS, REGISTRY_ROLES as REGISTRY_LOGIN_ROLES
from .safe_files import read_stack_text
from .stack_lifecycle import APPLY_COMMAND


COMPOSER_UPDATER_START = "  # Composer-as-updater start"
COMPOSER_UPDATER_END = "  # Composer-as-updater end"
COMPOSER_AGENT_START = "  # DjangoLux Composer agent start"
COMPOSER_AGENT_END = "  # DjangoLux Composer agent end"
# Hardened-topology socket wiring (dedicated shared volume, not a dlux_runtime subpath).
COMPOSER_EXEC_SOCKET_DIR = "/run/composer-exec"
COMPOSER_EXEC_SOCKET_PATH = "/run/composer-exec/composer-exec.sock"
COMPOSER_EXEC_SOCKET_VOLUME = "composer_exec_sock"
MINIMUM_DLUX_VERSION = (1, 5, 0)
# The read-only Docker proxy older generated blocks carry. Its container inspect
# hands any client every service's environment, so composer-executor answers the
# agent's reads instead and `check --fix` removes it (`_drop_docker_proxy`).
DOCKER_SOCKET_PROXY = "docker-socket-proxy"
# The DjangoLux scaffold's role comments that name the proxy, and their
# replacements in the scaffold, so a repaired block matches a new project's.
_PROXY_ROLE_COMMENTS = (
    (
        "  # Holds the real Docker socket and performs every write. Not network-facing: it\n"
        "  # watches the update trigger and serves the agent typed restart/recovery ops.\n",
        "  # Holds the real Docker socket and performs every Docker operation. Not\n"
        "  # network-facing: it watches the update trigger and serves the agent typed\n"
        "  # operations, including the few reads the agent needs, as bare fields only.\n",
    ),
    (
        "  # Outbound-only control-plane agent. Reads Docker via the proxy, delegates all\n"
        "  # writes to composer-executor, and relays status. DLUX owns backup/maintenance.\n",
        "  # Outbound-only control-plane agent. Has no Docker access: it asks\n"
        "  # composer-executor for its reads and writes, and relays status. DLUX owns\n"
        "  # backup/maintenance.\n",
    ),
)
# The comment above the docker_proxy network, the same in the DjangoLux scaffold.
DOCKER_PROXY_NETWORK_COMMENT = (
    "  # Private network of the Docker-control services: composer-executor and\n"
    "  # composer-agent.\n"
)
# What the scaffolds and earlier migrations wrote above that network.
_PROXY_NETWORK_COMMENTS = (
    "  # Isolated, internet-less path for the Docker-control services: the agent's\n"
    "  # read-only route to docker-socket-proxy, plus composer-executor (off egress).\n",
    "  # Docker-control path: the agent's read-only route to docker-socket-proxy,\n"
    "  # plus composer-executor.\n",
    "  # Isolated path from composer-updater to the docker-socket-proxy only.\n",
    "  # Isolated path from composer-agent to the docker-socket-proxy only.\n",
)
# Lets the deploying role read the project's 0600 .secrets/.env. DAC_OVERRIDE is
# in Docker's default set; DAC_READ_SEARCH is not, because it also unlocks
# open_by_handle_at, which walks out of any bind mount onto the host filesystem.
DEPLOYER_READ_CAP = "DAC_OVERRIDE"
RETIRED_DEPLOYER_READ_CAP = "DAC_READ_SEARCH"
# `ocr` (DjangoLux 1.15 OCR) is also startable/stoppable from the Operations panel.
# `worker` runs DjangoLux's tasks from stack schema 5; `celery` is project-only there.
SAFE_RESTART_CANDIDATES = ("web", "worker", "celery", "smtp-relay", "caddy", "nginx", "ocr")
RESTART_LABELS = {
    "web": "safe",
    "worker": "safe",
    "celery": "safe",
    "smtp-relay": "safe",
    "ocr": "safe",
    "caddy": "safe",
    "nginx": "safe",
    "db": "protected",
    "database": "protected",
    "postgres": "protected",
    "postgresql": "protected",
    "redis": "protected",
    "docker-socket-proxy": "protected",
    "composer-agent": "protected",
    "composer-executor": "protected",
    "composer-updater": "protected",
    "dlux-updater": "protected",
}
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


class AgentInstallError(RuntimeError):
    pass


def _service_names(contents: str) -> set[str]:
    match = re.search(r"(?ms)^services:\s*\n(.*?)(?=^volumes:\s*$|^networks:\s*$|\Z)", contents)
    if not match:
        raise AgentInstallError("Could not find a standard top-level Compose services block.")
    return set(re.findall(r"(?m)^  ([A-Za-z0-9_-]+):\s*$", match.group(1)))


def _declared_networks(contents: str) -> set[str]:
    match = re.search(r"(?ms)^networks:\s*\n(.*?)(?=^\S|\Z)", contents)
    if not match:
        return set()
    return set(re.findall(r"(?m)^  ([A-Za-z0-9_-]+):\s*$", match.group(1)))


def _block_bodies(block: str) -> Dict[str, str]:
    entries = list(re.finditer(r"(?m)^  ([A-Za-z0-9_-]+):[ \t]*$", block))
    bodies: Dict[str, str] = {}
    for index, entry in enumerate(entries):
        end = entries[index + 1].start() if index + 1 < len(entries) else len(block)
        bodies[entry.group(1)] = block[entry.start() : end]
    return bodies


def _service_networks(body: str) -> list[str]:
    match = re.search(r"(?ms)^    networks:[ \t]*\n((?:^      -[ \t]+\S+[ \t]*\n?)+)", body)
    if not match:
        return []
    return re.findall(r"(?m)^      -[ \t]+(\S+)[ \t]*$", match.group(1))


def _environment_value(body: str, key: str) -> str:
    match = re.search(rf'(?m)^      {re.escape(key)}:[ \t]*"?(.*?)"?[ \t]*$', body)
    return match.group(1) if match else ""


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


def _generated_block_span(contents: str):
    """(start, end) of the generated Composer resident block, or None."""
    if COMPOSER_AGENT_START not in contents or COMPOSER_AGENT_END not in contents:
        return None
    start = contents.index(COMPOSER_AGENT_START)
    return start, contents.index(COMPOSER_AGENT_END, start) + len(COMPOSER_AGENT_END)


def _ensure_deployer_read_cap(contents: str, project_slug: str) -> str:
    """Give the deploying role ``cap_add: DAC_OVERRIDE`` and nothing broader.

    The deployer runs ``docker compose up``, which reads the project's 0600
    ``.secrets/.env``; under ``cap_drop: ALL`` a UID-0 process cannot read a
    file it does not own, so the deploy fails the secrets guard. Stacks from
    before the capability was required gain it here, and stacks that carry the
    retired ``DAC_READ_SEARCH`` have it swapped out on every role. Targeted edit
    rather than a full block re-render, because the dlux scaffold and the
    composer generator emit slightly different blocks.
    """
    span = _generated_block_span(contents)
    if span is None:
        return contents
    start, end = span
    block = contents[start:end]
    bodies = _block_bodies(block)
    deployer = "composer-executor" if "composer-executor" in bodies else (
        "composer-agent" if "composer-agent" in bodies else "")
    if not deployer:
        return contents
    retired = re.compile(rf"(?m)^      - {RETIRED_DEPLOYER_READ_CAP}[ \t]*\n")
    granted = re.compile(rf"(?m)^      - {DEPLOYER_READ_CAP}[ \t]*$")
    for service, body in bodies.items():
        healed = body
        if service == deployer:
            if retired.search(healed):
                replacement = "" if granted.search(healed) else f"      - {DEPLOYER_READ_CAP}\n"
                healed = retired.sub(replacement, healed, count=1)
            if not granted.search(healed):
                cap_drop = re.compile(r"(?m)^    cap_drop:\n      - ALL\n")
                if not cap_drop.search(healed):
                    raise AgentInstallError(
                        f"Cannot add the secrets read capability: {deployer} has no recognized cap_drop block."
                    )
                healed = cap_drop.sub(
                    f"    cap_drop:\n      - ALL\n    cap_add:\n      - {DEPLOYER_READ_CAP}\n",
                    healed,
                    count=1,
                )
        else:
            healed = retired.sub("", healed)
            healed = re.sub(r"(?m)^    cap_add:[ \t]*\n(?!      - )", "", healed)
        if healed != body:
            block = block.replace(body, healed, 1)
    return contents[:start] + block + contents[end:]


def _retire_proxy_network_comment(contents: str) -> str:
    for old in _PROXY_NETWORK_COMMENTS:
        contents = contents.replace(old, DOCKER_PROXY_NETWORK_COMMENT)
    return contents


def _drop_docker_proxy(contents: str, project_slug: str = "") -> str:
    """Remove docker-socket-proxy from the generated block of a hardened stack.

    The agent's reads go to composer-executor, and the proxy's container inspect
    would hand a compromised agent every service's environment. Takes out the
    proxy service with the comment lines above it, the agent's ``DOCKER_HOST``
    pointing at it, and its ``depends_on`` entry. Only for the hardened topology,
    and only inside the generated block: a proxy the operator added elsewhere is
    theirs. `_apply_stack_migration` removes the proxy's container on apply.
    """
    span = _generated_block_span(contents)
    if span is None:
        return contents
    start, end = span
    block = contents[start:end]
    bodies = _block_bodies(block)
    if "composer-executor" not in bodies or DOCKER_SOCKET_PROXY not in bodies:
        return contents
    header = re.search(rf"(?m)^  {DOCKER_SOCKET_PROXY}:[ \t]*$", block)
    following = re.search(r"(?m)^  [A-Za-z0-9_-]+:[ \t]*$", block[header.end():])
    service_end = header.end() + following.start() if following else block.index(COMPOSER_AGENT_END)
    # The next service's own comments sit between the proxy body and its header.
    lines = block[header.start():service_end].splitlines(keepends=True)
    while lines and (not lines[-1].strip() or lines[-1].startswith("  #")):
        lines.pop()
    service_end = header.start() + len("".join(lines))
    # The proxy's own comments sit right above its header, below the start marker.
    above = block[:header.start()].splitlines(keepends=True)
    while above and above[-1].startswith("  #") and not above[-1].startswith(COMPOSER_AGENT_START):
        above.pop()
    service_start = len("".join(above))
    tail = block[service_end:]
    if tail.startswith("\n") and (not above or above[-1].strip() == "" or above[-1].startswith(COMPOSER_AGENT_START)):
        tail = tail[1:]
    block = block[:service_start] + tail
    agent = _block_bodies(block).get("composer-agent", "")
    if agent:
        healed = re.sub(
            rf'(?m)^      DOCKER_HOST:[ \t]*"?tcp://{DOCKER_SOCKET_PROXY}:2375"?[ \t]*\n', "", agent
        )
        healed = _drop_depends_on_entry(healed, DOCKER_SOCKET_PROXY)
        block = block.replace(agent, healed, 1)
    block = re.sub(
        rf'(?m)^(      COMPOSER_EXCLUDE_SERVICES:[ \t]*"?[^"\n]*?),{DOCKER_SOCKET_PROXY}(?=[,"\n])', r"\1", block
    )
    for old, new in _PROXY_ROLE_COMMENTS:
        block = block.replace(old, new)
    return _retire_proxy_network_comment(contents[:start] + block + contents[end:])


def _ensure_nested_role_commands(contents: str) -> str:
    """Normalize generated resident role commands to the nested CLI shape."""
    updated = contents
    for service, first, second in (
        ("composer-agent", "agent", "run"),
        ("composer-executor", "executor", "run"),
    ):
        span = _service_block_span(updated, service)
        if span is None:
            continue
        block = updated[span[0]:span[1]]
        old = f"    command:\n      - {first}\n"
        new = f"    command:\n      - {first}\n      - {second}\n"
        if old in block and new not in block:
            block = block.replace(old, new, 1)
            updated = updated[:span[0]] + block + updated[span[1]:]
    return updated


def _ensure_registry_login(contents: str) -> str:
    """Pass the private-registry login to composer-agent and composer-executor.

    Each key is added after the role's ``WEB_IMAGE`` as ``"${KEY:-}"``, empty
    unless ``.secrets/.env`` sets it, and only where the role does not set the
    key already: a value the operator wrote stays.
    """
    span = _generated_block_span(contents)
    if span is None:
        return contents
    start, end = span
    block = contents[start:end]
    for service, body in _block_bodies(block).items():
        if service not in REGISTRY_LOGIN_ROLES:
            continue
        missing = [
            f'      {key}: "${{{key}:-}}"\n'
            for key in REGISTRY_LOGIN_KEYS
            if not re.search(rf"(?m)^      {key}:", body)
        ]
        if not missing:
            continue
        anchor = re.search(r"(?m)^      WEB_IMAGE:.*\n", body) or re.search(r"(?m)^    environment:[ \t]*\n", body)
        if not anchor:
            raise AgentInstallError(f"Cannot pass the registry login: {service} has no environment block.")
        block = block.replace(body, body[:anchor.end()] + "".join(missing) + body[anchor.end():], 1)
    return contents[:start] + block + contents[end:]


#: The network-facing agent asks composer-executor for every deploy, so it has no use for the secrets file.
AGENT_SECRETS_MASK = """      # The agent never needs the secrets file: an empty folder hides it.
      - type: tmpfs
        target: "${PWD}/.secrets"
        tmpfs:
          size: 65536
"""
#: One cover for each place a secrets file is read from (``secrets_manager.PLAINTEXT_ENV_CANDIDATES``).
AGENT_MASKS = {
    ".secrets": AGENT_SECRETS_MASK,
    "secrets": AGENT_SECRETS_MASK.replace("/.secrets", "/secrets"),
    ".env": """      # The agent never needs the secrets file: an empty file hides it.
      - type: bind
        source: /dev/null
        target: "${PWD}/.env"
        read_only: true
""",
}


def _maskable(project_root: Path) -> List[str]:
    """The places a mask can cover: Docker cannot create a mount point inside the read-only project
    mount, so covering one that is not there keeps the agent from starting."""
    places = []
    for place in AGENT_MASKS:
        path = project_root / place
        if not (path.is_file() if place == ".env" else path.is_dir()):
            continue
        if path.is_symlink():
            real = path.resolve()
            hidden = any(real.is_relative_to((project_root / folder).resolve()) for folder in places)
            if hidden or not real.is_relative_to(project_root):
                continue
        places.append(place)
    return places


def _hide_agent_secrets(contents: str, places=(".secrets",)) -> str:
    """Cover ``places`` in composer-agent's read-only view of the project, and take off a generated
    cover whose place is gone.

    Only in the executor topology, where the agent deploys nothing itself, and only
    when its volumes are the generated list with the project bind mount first.
    """
    span = _generated_block_span(contents)
    if span is None:
        return contents
    start, end = span
    block = contents[start:end]
    bodies = _block_bodies(block)
    body = bodies.get("composer-agent", "")
    if "composer-executor" not in bodies:
        return contents
    changed = body
    for place, mask in AGENT_MASKS.items():
        if place not in places:
            changed = changed.replace(mask, "", 1)
    anchor = re.search(r"(?m)^    volumes:[ \t]*\n      - [\"']?\$\{PWD\}:\$\{PWD\}:ro[\"']?[ \t]*\n", changed)
    if anchor:
        at = anchor.end()
        for place, mask in AGENT_MASKS.items():
            if changed.startswith(mask, at):
                at += len(mask)
            elif place in places and not re.search(
                rf"(?m)^(?![ \t]*#).*[/\"' ]{re.escape(place)}(?=[/:\"'\s]|$)", changed
            ):
                changed = changed[:at] + mask + changed[at:]
                at += len(mask)
    return contents[:start] + block.replace(body, changed, 1) + contents[end:] if changed != body else contents


def _with_agent_secrets_hidden(transform, project_root: Path):
    places = _maskable(project_root)
    return lambda contents, project_slug: _hide_agent_secrets(transform(contents, project_slug), places)


def readable_secrets(model: Mapping[str, Any], project_root) -> List[str]:
    """The secrets places composer-agent can read, by its mounts in the resolved Compose model."""
    root = Path(project_root).resolve()
    services = model.get("services") if isinstance(model.get("services"), dict) else {}
    mounts = [volume for volume in (services.get("composer-agent") or {}).get("volumes") or () if isinstance(volume, dict)]
    found = []
    for place in (".env", "secrets/.env", ".secrets/.env"):
        if not (root / place).is_file():
            continue
        inside = str(root / place)
        over = [
            volume for volume in mounts
            if inside == str(volume.get("target") or "").rstrip("/")
            or inside.startswith(str(volume.get("target") or "").rstrip("/") + "/")
        ]
        nearest = max(over, key=lambda volume: len(str(volume.get("target") or "").rstrip("/")), default=None)
        if nearest and nearest.get("type") == "bind" and nearest.get("source") != "/dev/null":
            found.append(place)
    return found


def drop_stale_masks(project_dir, compose_files, *, apply=False, environment=None, command_runner=None) -> Dict[str, Any]:
    """Take off the generated covers whose place is gone: with one, Docker cannot start composer-agent."""
    from . import compose_edit

    root = Path(project_dir).resolve()
    updates = {}
    for value in compose_files:
        path = root / value
        if not path.is_file():
            continue
        contents = read_stack_text(path)
        present = [place for place, mask in AGENT_MASKS.items() if mask in contents]
        gone = [place for place in present if not (root / place).exists()]
        if gone:
            updated = _hide_agent_secrets(contents, [place for place in present if place not in gone])
            if updated != contents:
                updates[path] = updated
    result = {"applied": False, "files": [str(path.relative_to(root)) for path in updates], "backup_root": ""}
    if apply and updates:
        result["backup_root"] = compose_edit.guarded_write(
            root, compose_files, updates, "agent",
            lambda change: change[0][:3] == ("services", "composer-agent", "volumes"),
            environment=environment, command_runner=command_runner,
        )
        result["applied"] = True
    return result


def _transform_compose(contents: str, project_slug: str) -> str:
    if COMPOSER_AGENT_START in contents:
        if (
            contents.count(COMPOSER_AGENT_START) != 1
            or contents.count(COMPOSER_AGENT_END) != 1
            or contents.count("  composer-agent:\n") != 1
        ):
            raise AgentInstallError("The existing Composer agent block is incomplete.")
        if COMPOSER_UPDATER_START in contents or "  composer-updater:\n" in contents:
            raise AgentInstallError("The project contains both agent and legacy updater services.")
        if not re.search(r"(?m)^  composer_agent_state:\s*$", contents):
            raise AgentInstallError("The existing Composer agent has no dedicated state volume.")
        # An agent-only block keeps Docker authority on the network-facing agent
        # through a write-enabled proxy; `agent enable` never leaves one behind.
        return _transform_to_hardened(contents, project_slug)
    if contents.count(COMPOSER_UPDATER_START) != 1 or contents.count(COMPOSER_UPDATER_END) != 1:
        raise AgentInstallError("No single recognized generated composer-updater block was found.")
    services = _service_names(contents)
    if "composer-updater" not in services or "docker-socket-proxy" not in services:
        raise AgentInstallError("The marked legacy updater block is not a recognized topology.")
    if "composer-agent" in services:
        raise AgentInstallError("An unmarked composer-agent service already exists.")
    start = contents.index(COMPOSER_UPDATER_START)
    end = contents.index(COMPOSER_UPDATER_END, start) + len(COMPOSER_UPDATER_END)
    topology = _legacy_topology(contents[start:end], project_slug)
    declared = _declared_networks(contents)
    referenced = set(topology["executor_networks"]) | set(topology["agent_networks"])
    missing = sorted(referenced - declared)
    if declared and missing:
        raise AgentInstallError(
            "The legacy updater references undeclared networks: " + ", ".join(missing)
        )
    updated = contents[:start] + _hardened_stack(project_slug, services, topology) + contents[end:]
    volume_anchor = re.compile(r"(?m)^  dlux_runtime:\s*$")
    if len(volume_anchor.findall(updated)) != 1:
        raise AgentInstallError("Expected one generated dlux_runtime volume anchor.")
    updated = volume_anchor.sub(
        f"  dlux_runtime:\n  composer_agent_state:\n  {COMPOSER_EXEC_SOCKET_VOLUME}:", updated, count=1
    )
    return _retire_proxy_network_comment(updated)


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


def _transform_to_installed(contents: str, project_slug: str) -> str:
    """Install the hardened Composer trio into a stack that has none.

    DjangoLux 1.8.0 hands its inline updates to Composer, so Composer is a
    required service in a DjangoLux deployment, not only the deployer. Projects
    generated by the 1.8.0 scaffold already ship this block; this transform is
    for the ones generated before it.

    A no-op (returns the contents unchanged) when any Composer service already
    exists, so `check --fix` can call it unconditionally.
    """
    services = _service_names(contents)
    if services & {"composer-agent", "composer-executor", "composer-updater"}:
        return contents
    if COMPOSER_AGENT_START in contents or COMPOSER_UPDATER_START in contents:
        return contents
    if not re.search(r"(?m)^  dlux_runtime:\s*$", contents):
        raise AgentInstallError(
            "No dlux_runtime volume declared; this does not look like a generated "
            "DjangoLux project."
        )
    if "docker-socket-proxy" in services:
        raise AgentInstallError(
            "A docker-socket-proxy service exists without any Composer service; "
            "Composer refuses to guess what owns it."
        )

    topology = _fresh_topology(contents, project_slug)
    volumes_anchor = re.search(r"(?m)^volumes:[ \t]*$", contents)
    if not volumes_anchor:
        raise AgentInstallError("Could not find a top-level Compose volumes block.")
    block = _hardened_stack(project_slug, services, topology)
    updated = (
        contents[: volumes_anchor.start()]
        + block.rstrip("\n")
        + "\n\n"
        + contents[volumes_anchor.start():]
    )

    runtime_anchor = re.compile(r"(?m)^  dlux_runtime:[ \t]*$")
    if len(runtime_anchor.findall(updated)) != 1:
        raise AgentInstallError("Expected one dlux_runtime volume anchor.")
    updated = runtime_anchor.sub(
        "  dlux_runtime:\n  composer_agent_state:\n"
        f"  {COMPOSER_EXEC_SOCKET_VOLUME}:",
        updated,
        count=1,
    )

    declared = _declared_networks(updated)
    if "docker_proxy" not in declared:
        # Internal only when the agent has a separate egress route; otherwise
        # this network is its only one and must not cut off the control plane.
        isolation = "\n    internal: true" if "egress" in declared else ""
        networks_anchor = re.search(r"(?m)^networks:[ \t]*$", updated)
        if not networks_anchor:
            raise AgentInstallError("Could not find a top-level Compose networks block.")
        insert_at = networks_anchor.end()
        updated = (
            updated[:insert_at]
            + "\n" + DOCKER_PROXY_NETWORK_COMMENT.rstrip("\n")
            + f"\n  docker_proxy:{isolation}"
            + updated[insert_at:]
        )
    return updated


# Markers the DjangoLux scaffold wrapped its updater service in, before 1.8.0
# retired it.
DLUX_UPDATER_START = "  # DjangoLux updater start"
DLUX_UPDATER_END = "  # DjangoLux updater end"

# The init containers a migrated stack gains, mirroring the 1.8.0 scaffold.
# Declared on worker (stack schema 5), else celery, never on web: a pre_start
# step inherits its service's mounts and
# dlux_reconcile writes the runtime pointer, which is read-only on web — there it
# swallows the error and no-ops forever. DLUX_BOOT_GATE=off is required because a
# step also inherits the entrypoint, whose gate waits on these very migrations.
DLUX_PRE_START_BLOCK = """    pre_start:
      - environment:
          DLUX_BOOT_GATE: "off"
        command: ["python", "-m", "dlux.updater.supervisor", "--no-watch", "--", "python", "manage.py", "dlux_reconcile"]
      - environment:
          DLUX_BOOT_GATE: "off"
        command: ["sh", "-c", "python -m dlux.updater.supervisor --no-watch -- python manage.py migrator ${DLUX_MIGRATOR_FLAGS:-}"]
"""


def _service_block_span(contents: str, service: str):
    """(start, end) of a service's block in the services section, or None."""
    section = re.search(r"(?ms)^services:\s*\n(.*?)(?=^volumes:\s*$|^networks:\s*$|\Z)", contents)
    if not section:
        return None
    header = re.search(rf"(?m)^  {re.escape(service)}:[ \t]*$", contents)
    if not header or not (section.start() <= header.start() < section.end()):
        return None
    nxt = re.search(r"(?m)^  [A-Za-z0-9_-]+:[ \t]*$", contents[header.end():section.end()])
    end = header.end() + nxt.start() if nxt else section.end()
    return header.start(), end


def _drop_depends_on_entry(block: str, service: str) -> str:
    """Remove one `depends_on` entry, and the key itself if it empties."""
    entry = re.compile(
        rf"(?m)^      {re.escape(service)}:[ \t]*\n(?:^        \S.*\n)*"
    )
    updated = entry.sub("", block)
    # A `depends_on:` with no children is not valid Compose.
    return re.sub(
        r"(?m)^    depends_on:[ \t]*\n(?=(?:^    \S|^  \S|\Z))", "", updated
    )


def init_container_host(services) -> str:
    """The service that carries DjangoLux's init containers: `worker` from stack
    schema 5, `celery` before it."""
    return "worker" if "worker" in services else "celery"


def _transform_to_init_containers(contents: str, project_slug: str) -> str:
    """Retire the dlux-updater service in favour of Compose init containers.

    DjangoLux 1.8.0 hands update execution to Composer, which left that service
    with only boot work — runtime reconcile and migrations — and small JSON
    writes the task schedule now carries. Both become `pre_start` steps on the
    task service (`init_container_host`), so Compose enforces the ordering and a
    failed migration stops the stack instead of half-starting it.

    A no-op when the stack has already been migrated, so `check --fix` may call
    it unconditionally.
    """
    services = _service_names(contents)
    host = init_container_host(services)
    span = _service_block_span(contents, host)
    if span is None:
        raise AgentInstallError(
            "No 'worker' or 'celery' service found; the DjangoLux init containers "
            "have nowhere to run."
        )
    if "dlux-updater" not in services and "    pre_start:" in contents[span[0]:span[1]]:
        return contents

    updated = contents
    if "dlux-updater" in services:
        if DLUX_UPDATER_START in updated and DLUX_UPDATER_END in updated:
            start = updated.index(DLUX_UPDATER_START)
            end = updated.index(DLUX_UPDATER_END, start) + len(DLUX_UPDATER_END) + 1
            updated = updated[:start] + updated[end:]
        else:
            from .stack_cleanup import remove_obsolete_service_blocks

            updated, removed = remove_obsolete_service_blocks(updated, {"dlux-updater"})
            if "dlux-updater" not in removed:
                raise AgentInstallError(
                    "Could not locate a removable 'dlux-updater' service block."
                )

    # Nothing may still declare a dependency on the removed service.
    for name in _service_names(updated):
        span = _service_block_span(updated, name)
        if span is None:
            continue
        block = updated[span[0]:span[1]]
        rewritten = _drop_depends_on_entry(block, "dlux-updater")
        if rewritten != block:
            updated = updated[:span[0]] + rewritten + updated[span[1]:]

    # The migrator moved ahead of the health gate, so the post-start hook that
    # ran it afterwards would now be a second, redundant migrator run.
    web = _service_block_span(updated, "web")
    if web is not None:
        block = updated[web[0]:web[1]]
        stripped = re.sub(rf'(?m)^      {re.escape(POST_START_LABEL)}:.*\n', "", block)
        stripped = re.sub(r"(?m)^    post_start:[ \t]*\n(?:^(?:      .*)?\n)*", "", stripped)
        # Drop a `labels:` key left with no children.
        stripped = re.sub(r"(?m)^    labels:[ \t]*\n(?=(?:^    \S|^  \S|\Z))", "", stripped)
        updated = updated[:web[0]] + stripped + updated[web[1]:]

    span = _service_block_span(updated, host)
    block = updated[span[0]:span[1]]
    if "    pre_start:" not in block:
        anchor = re.search(r"(?m)^    volumes:[ \t]*$", block)
        if not anchor:
            raise AgentInstallError(f"The '{host}' service declares no volumes block.")
        block = block[:anchor.start()] + DLUX_PRE_START_BLOCK + block[anchor.start():]
    # The steps write the runtime pointer and collect static.
    block = block.replace("dlux_runtime:/opt/dlux-runtime:ro", "dlux_runtime:/opt/dlux-runtime:rw")
    block = re.sub(r"(?m)^(      - static:/app/staticfiles):ro$", r"\1:rw", block)
    updated = updated[:span[0]] + block + updated[span[1]:]
    return updated


def _ensure_environment_value(block: str, key: str, value: str) -> str:
    line = f'      {key}: "{value}"\n'
    pattern = re.compile(rf"(?m)^      {re.escape(key)}:[ \t]*.*\n")
    if pattern.search(block):
        return pattern.sub(line, block, count=1)
    if "    environment:\n" in block:
        return block.replace("    environment:\n", "    environment:\n" + line, 1)
    header = re.match(r"(?m)^  ([A-Za-z0-9_-]+):[ \t]*\n", block)
    if not header:
        return block
    return block[:header.end()] + "    environment:\n" + line + block[header.end():]


def _transform_dev_init_override(contents: str, project_slug: str) -> str:
    """Normalize compose.dev.yml after dlux-updater moves to init containers."""
    updated = contents
    if "  dlux-updater:\n" in updated:
        from .stack_cleanup import remove_obsolete_service_blocks

        updated, _removed = remove_obsolete_service_blocks(updated, {"dlux-updater"})
    updated = _migrate_dlux_updater_command(updated, project_slug)
    for service in ("web", "worker", "celery"):
        span = _service_block_span(updated, service)
        if span is None:
            continue
        block = updated[span[0]:span[1]]
        if service != "web":
            block = block.replace(
                "dlux_runtime:/opt/dlux-runtime:ro",
                "dlux_runtime:/opt/dlux-runtime:rw",
            )
        block = _ensure_environment_value(block, "DLUX_INLINE_UPDATES_ENABLED", "False")
        updated = updated[:span[0]] + block + updated[span[1]:]
    return updated


def _transform_to_hardened(contents: str, project_slug: str) -> str:
    """Rewrite a current composer-agent block into the hardened topology:
    composer-executor (sole Docker authority) + an agent that asks it for reads
    and writes. Idempotent, and refuses anything it does not recognize."""
    if COMPOSER_AGENT_START not in contents:
        raise AgentInstallError(
            "No recognized composer-agent block to harden. Run 'composer agent enable' first."
        )
    if (
        contents.count(COMPOSER_AGENT_START) != 1
        or contents.count(COMPOSER_AGENT_END) != 1
        or contents.count("  composer-agent:\n") != 1
    ):
        raise AgentInstallError("The existing Composer agent block is incomplete.")
    services = _service_names(contents)
    # Already hardened: no re-render, but heal a missing secrets read capability.
    if "composer-executor" in services:
        if "  composer-executor:\n" not in contents:
            raise AgentInstallError("An unmarked composer-executor service already exists.")
        normalized = _drop_docker_proxy(_ensure_deployer_read_cap(contents, project_slug), project_slug)
        return _ensure_registry_login(_ensure_nested_role_commands(normalized))
    if "composer-agent" not in services or "docker-socket-proxy" not in services:
        raise AgentInstallError("The marked agent block is not a recognized topology.")
    if COMPOSER_UPDATER_START in contents or "  composer-updater:\n" in contents:
        raise AgentInstallError("The project contains both agent and legacy updater services.")
    start = contents.index(COMPOSER_AGENT_START)
    end = contents.index(COMPOSER_AGENT_END, start) + len(COMPOSER_AGENT_END)
    block = contents[start:end]
    topology = _current_agent_topology(block, project_slug)
    declared = _declared_networks(contents)
    referenced = set(topology["executor_networks"]) | set(topology["agent_networks"])
    missing = sorted(referenced - declared)
    if declared and missing:
        raise AgentInstallError(
            "The agent block references undeclared networks: " + ", ".join(missing)
        )
    updated = contents[:start] + _hardened_stack(project_slug, services, topology) + contents[end:]
    volume_anchor = re.compile(r"(?m)^  composer_agent_state:\s*$")
    if len(volume_anchor.findall(updated)) != 1:
        raise AgentInstallError("Expected one generated composer_agent_state volume anchor.")
    updated = volume_anchor.sub(
        f"  composer_agent_state:\n  {COMPOSER_EXEC_SOCKET_VOLUME}:", updated, count=1
    )
    return _retire_proxy_network_comment(updated)


def _post_start_blocks(contents: str) -> Dict[str, tuple[str, str]]:
    """Map service -> (raw post_start block, single command) for native hooks.

    Services whose hook holds anything other than exactly one ``- command:``
    entry are left out; those are not the generated shape and are not safe to
    fold into a single label.
    """
    match = re.search(r"(?ms)^services:\s*\n(.*?)(?=^volumes:\s*$|^networks:\s*$|\Z)", contents)
    if not match:
        return {}
    found: Dict[str, tuple[str, str]] = {}
    for service, body in _block_bodies(match.group(1)).items():
        # MULTILINE only: DOTALL here would let `.*` run past the end of the
        # hook and swallow the rest of the service body.
        block = re.search(r"(?m)^    post_start:[ \t]*\n(?:^(?:      .*)?\n)*", body)
        if not block:
            continue
        entries = re.findall(r"(?m)^      -\s+command:\s+(.+?)\s*$", block.group(0))
        if len(entries) != 1:
            continue
        found[service] = (block.group(0), entries[0])
    return found


def _transform_post_start_to_label(contents: str, project_slug: str) -> str:
    """Replace native Compose ``post_start`` hooks with the composer label.

    Compose runs a native hook itself, on container start, without composer's
    flags — while composer separately execs the same command after health with
    them. Two migrators overlap, one clearing staticfiles under the other. The
    label removes Compose as a runner and leaves composer the only one.
    """
    blocks = _post_start_blocks(contents)
    if not blocks:
        # Existing DLUX updater projects can have neither declaration: the
        # updater was enabled before the label contract existed, and its
        # surgical upgrade path never revisited the web service. This topology
        # is specific enough to install the standard DLUX migrator safely.
        if (
            "  dlux-updater:\n" not in contents
            or "  web:\n" not in contents
            or POST_START_LABEL in contents
        ):
            return contents
        body_match = re.search(
            r"(?ms)^  web:[ \t]*\n.*?(?=^  [A-Za-z0-9_-]+:[ \t]*$|^volumes:[ \t]*$|^networks:[ \t]*$|\Z)",
            contents,
        )
        if not body_match:
            return contents
        body = body_match.group(0)
        command = DEFAULT_MIGRATOR_COMMAND
        updater_module = re.search(
            r"\b(?:tools\.dlux_runtime_supervisor|dlux\.updater\.supervisor)\b",
            contents,
        )
        if updater_module:
            command = command.replace("dlux.updater.supervisor", updater_module.group(0))
        label_line = f'      {POST_START_LABEL}: "{command}"\n'
        if "    labels:\n" in body:
            updated_body = body.replace("    labels:\n", "    labels:\n" + label_line, 1)
        else:
            updated_body = body.replace("  web:\n", "  web:\n    labels:\n" + label_line, 1)
        return contents[: body_match.start()] + updated_body + contents[body_match.end() :]
    updated = contents
    for service, (block, command) in blocks.items():
        if f"{POST_START_LABEL}:" in block:
            continue
        label_line = f'      {POST_START_LABEL}: "{command}"\n'
        body_match = re.search(
            rf"(?ms)^  {re.escape(service)}:[ \t]*\n.*?(?=^  [A-Za-z0-9_-]+:[ \t]*$|\Z)", updated
        )
        if not body_match:
            continue
        body = body_match.group(0)
        if POST_START_LABEL in body:
            continue
        stripped = body.replace(block, "", 1)
        if "    labels:\n" in stripped:
            stripped = stripped.replace("    labels:\n", "    labels:\n" + label_line, 1)
        else:
            stripped = stripped.replace(
                f"  {service}:\n", f"  {service}:\n    labels:\n" + label_line, 1
            )
        updated = updated[: body_match.start()] + stripped + updated[body_match.end() :]
    return updated


def _unquote(value: str) -> str:
    value = str(value or "").strip()
    if len(value) >= 2 and value[0] == value[-1] and value[0] in "'\"":
        return value[1:-1]
    return value


def _is_local_tools_mount(source: str, target: str) -> bool:
    source = _unquote(source).rstrip("/")
    target = _unquote(target).rstrip("/")
    normalized_source = source.replace("\\", "/")
    return target in {
        "/app/tools",
        "/app/tools/smtp-relay",
        "/app/tools/smtp_relay",
        "/app/smtp-relay",
        "/app/smtp_relay",
    } and (
        normalized_source == "./tools"
        or normalized_source == "../tools"
        or normalized_source.endswith("/tools")
        or normalized_source.endswith("/tools/smtp-relay")
        or normalized_source.endswith("/tools/smtp_relay")
    )


def _volume_item_is_local_tools_mount(lines: list[str]) -> bool:
    first = lines[0].strip()
    if first.startswith("- "):
        value = first[2:].split("#", 1)[0].strip()
        short = _unquote(value)
        if ":" in short:
            parts = short.split(":")
            for index in range(1, len(parts)):
                if _is_local_tools_mount(":".join(parts[:index]), parts[index]):
                    return True

    source = target = kind = ""
    for line in lines:
        match = re.search(r"(?m)^\s+(source|target|type):\s*(.*?)\s*$", line)
        if not match:
            continue
        key, value = match.group(1), match.group(2).split("#", 1)[0].strip()
        if key == "source":
            source = value
        elif key == "target":
            target = value
        elif key == "type":
            kind = _unquote(value)
    return bool(source and target and kind in {"", "bind"} and _is_local_tools_mount(source, target))


def _drop_local_tools_mounts_from_service(block: str) -> str:
    lines = block.splitlines(keepends=True)
    output = []
    index = 0
    while index < len(lines):
        if not re.match(r"^    volumes:[ \t]*$", lines[index]):
            output.append(lines[index])
            index += 1
            continue

        header = lines[index]
        index += 1
        kept = []
        removed = False
        while index < len(lines) and not re.match(r"^    [A-Za-z0-9_-]+:[ \t]*$", lines[index]):
            if re.match(r"^      -", lines[index]):
                item = [lines[index]]
                index += 1
                while (
                    index < len(lines)
                    and not re.match(r"^      -", lines[index])
                    and not re.match(r"^    [A-Za-z0-9_-]+:[ \t]*$", lines[index])
                ):
                    item.append(lines[index])
                    index += 1
                if _volume_item_is_local_tools_mount(item):
                    removed = True
                else:
                    kept.extend(item)
            else:
                kept.append(lines[index])
                index += 1

        if not removed or any(re.match(r"^      -", line) for line in kept):
            output.append(header)
            output.extend(kept)
    return "".join(output)


def _drop_local_tools_mounts(contents: str) -> str:
    updated = contents
    spans = []
    for service in _service_names(contents):
        span = _service_block_span(contents, service)
        if span is not None:
            spans.append(span)
    for start, end in sorted(spans, reverse=True):
        block = updated[start:end]
        rewritten = _drop_local_tools_mounts_from_service(block)
        if rewritten != block:
            updated = updated[:start] + rewritten + updated[end:]
    return updated


def _ensure_restart_labels(contents: str, project_slug: str) -> str:
    updated = contents
    spans = []
    for service in _service_names(contents):
        if service not in RESTART_LABELS:
            continue
        span = _service_block_span(contents, service)
        if span is not None:
            spans.append((span[0], span[1], service))
    for start, end, service in sorted(spans, reverse=True):
        block = updated[start:end]
        if "org.dlux.restart" in block:
            continue
        label_line = f'      org.dlux.restart: "{RESTART_LABELS[service]}"\n'
        if "    labels:\n" in block:
            rewritten = block.replace("    labels:\n", "    labels:\n" + label_line, 1)
        else:
            rewritten = block.replace(
                f"  {service}:\n",
                f"  {service}:\n    labels:\n{label_line}",
                1,
            )
        updated = updated[:start] + rewritten + updated[end:]
    return updated


def _runtime_migration_floor(contents: str) -> tuple[int, int, int]:
    floor = (0, 0, 0)
    if "tools.dlux_runtime_supervisor" in contents or "/app/tools" in contents:
        floor = max(floor, DLUX_PACKAGED_RUNTIME_MIN)
    if "tools.smtp_relay" in contents or "/app/tools/smtp" in contents:
        floor = max(floor, DLUX_SMTP_RELAY_MIN)
    return floor


def _dlux_readiness_warning(project_root: Path) -> tuple[str, bool]:
    declarations = []
    for path in (project_root / "requirements.txt", project_root / "pyproject.toml"):
        try:
            declarations.append(read_stack_text(path))
        except OSError:
            continue
    if not declarations:
        return (
            "No dependency manifest is present, so the DjangoLux 1.5.0+ bridge could not be "
            "verified from this directory.",
            False,
        )
    combined = "\n".join(declarations)
    matches = re.findall(
        r"django-lux(?:\[[^\]]+\])?\s*(?:==|>=|~=)\s*[\"']?(\d+)\.(\d+)(?:\.(\d+))?",
        combined,
        flags=re.IGNORECASE,
    )
    if matches:
        versions = [tuple(int(part or 0) for part in match) for match in matches]
        if max(versions) >= MINIMUM_DLUX_VERSION:
            return "", False
        return "DjangoLux 1.5.0 or newer is required for the typed local agent bridge.", True
    if re.search(r"django-lux", combined, flags=re.IGNORECASE):
        return "Could not verify that the declared DjangoLux dependency is 1.5.0 or newer.", True
    return "Could not find a DjangoLux dependency declaration to verify the local agent bridge.", True


def _backup_root(project_root: Path) -> Path:
    base = project_root / ".xclude" / "dlux-agent-bootstrap"
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    destination = base / stamp
    suffix = 1
    while destination.exists():
        suffix += 1
        destination = base / f"{stamp}-{suffix}"
    return destination


def _write_compose(project_root: Path, compose_path: Path, contents: str) -> Path:
    """Archive ``compose_path`` under a new backup root, then rewrite it in place; return the backup root."""
    backup_root = _backup_root(project_root)
    safe_files.archive_stack_file(
        compose_path, backup_root / compose_path.relative_to(project_root), root=project_root
    )
    safe_files.rewrite_stack_file(compose_path, contents, root=project_root)
    return backup_root


def _selected_compose_path(project_dir: str, compose_file: str) -> tuple[Path, str, Path]:
    project_root = Path(project_dir).resolve()
    selected_file = compose_file or (
        "compose.yml" if (project_root / "compose.yml").is_file() else "docker-compose.yml"
    )
    compose_path = (project_root / selected_file).resolve()
    if not compose_path.is_relative_to(project_root) or not compose_path.is_file():
        raise AgentInstallError("The selected Compose file must exist inside the project directory.")
    return project_root, selected_file, compose_path


def dlux_runtime_migration_floor(project_dir: str = ".", *, compose_file: str = ""):
    _project_root, _selected_file, compose_path = _selected_compose_path(project_dir, compose_file)
    return _runtime_migration_floor(read_stack_text(compose_path))


#: What the generated-block migrations may change on a service that is not one of Composer's.
_MIGRATED_KEYS = ("command", "depends_on", "entrypoint", "networks", "post_start", "pre_start", "volumes")
_MIGRATED_SERVICES = frozenset({
    "composer-agent", "composer-executor", "composer-updater", "dlux-updater", "docker-proxy", "docker-socket-proxy",
})


def _migration_change(change) -> bool:
    """Is this difference in the resolved stack one a generated-block migration means to make?"""
    from . import compose_edit

    path = change[0]
    if path[:1] in (("networks",), ("volumes",)):
        return len(path) == 2
    if path[:1] != ("services",) or len(path) < 2:
        return False
    if path[1] in _MIGRATED_SERVICES:
        return True
    if len(path) >= 4 and path[2] == "labels":
        return path[3].startswith("org.dlux.")
    if len(path) == 3 and path[2] in ("labels", "environment"):
        given = [side for side in change[1:] if isinstance(side, Mapping)]
        ours = ("org.dlux.",) if path[2] == "labels" else ("DLUX_", "COMPOSER_")
        return bool(given) and all(str(key).startswith(ours) for side in given for key in side)
    service, name = compose_edit.variable(change)
    if service and name:
        return name.startswith(("DLUX_", "COMPOSER_"))
    return len(path) >= 3 and path[2] in _MIGRATED_KEYS


def _resolved(command_runner, project_root: Path, contents: str, *, base: Optional[Path] = None) -> Dict[str, Any]:
    """The stack ``contents`` resolves to (over ``base``, when given). Raises when Compose refuses it."""
    result = command_runner(
        ["docker", "compose", "--project-directory", str(project_root),
         *(["-f", str(base)] if base else []), "-f", "-", "config", "--format", "json"],
        cwd=str(project_root),
        check=False,
        capture_output=True,
        text=True,
        input=contents,
    )
    if result.returncode != 0:
        detail = str(result.stderr or "").strip()[:1000]
        raise AgentInstallError(
            "docker compose config failed" + (" for the dev override" if base else "")
            + "; no project files were changed" + (f": {detail}" if detail else "")
        )
    try:
        model = json.loads(result.stdout or "")
    except (TypeError, ValueError):
        model = None
    if not isinstance(model, dict):
        raise AgentInstallError("docker compose config gave no readable configuration; no project files were changed")
    return model


def _validate_migration(command_runner, project_root: Path, contents: str, updated: str, *, base=None) -> None:
    """The new file resolves, and differs from the old one only where the migration means it to."""
    from . import compose_edit

    after = _resolved(command_runner, project_root, updated, base=base)
    if updated != contents:
        before = _resolved(command_runner, project_root, contents, base=base)
        try:
            compose_edit.compare(before, after, _migration_change)
        except compose_edit.StackCleanupError as exc:
            raise AgentInstallError(str(exc)) from exc


def _apply_stack_migration(
    project_dir: str,
    *,
    compose_file: str,
    transform,
    redeploy_command: str,
    apply: bool,
    allow_unverified_dlux: bool,
    include_diff: bool,
    command_runner,
) -> Dict[str, Any]:
    """Shared dry-run-first stack migration: transform the Compose file, and on
    --apply validate with `docker compose config`, back up to .xclude/, and
    atomically write. Used by both agent enable and executor enable."""
    project_root, selected_file, compose_path = _selected_compose_path(project_dir, compose_file)
    contents = read_stack_text(compose_path)
    name_match = re.search(r"(?m)^name:\s*([A-Za-z0-9_-]+)\s*$", contents)
    if not name_match:
        raise AgentInstallError("Could not determine the generated Compose project name.")
    if transform in (_transform_compose, _transform_to_hardened, _transform_to_installed):
        transform = _with_agent_secrets_hidden(transform, project_root)
    updated = transform(contents, name_match.group(1))
    changed = [str(compose_path.relative_to(project_root))] if updated != contents else []
    warning, blocking = _dlux_readiness_warning(project_root) if changed else ("", False)
    result: Dict[str, Any] = {
        "applied": False,
        "files": changed,
        "command": redeploy_command if changed else "",
        "backup_root": "",
        "warnings": [warning] if warning else [],
    }
    if include_diff and changed:
        result["diff"] = "".join(
            difflib.unified_diff(
                contents.splitlines(keepends=True),
                updated.splitlines(keepends=True),
                fromfile=f"a/{selected_file}",
                tofile=f"b/{selected_file}",
            )
        )
    if not apply:
        return result
    if warning and blocking and not allow_unverified_dlux:
        raise AgentInstallError(f"{warning} Upgrade DjangoLux first or pass --allow-unverified-dlux.")
    safe_files.ensure_utf8([compose_path])
    if not shutil.which("docker"):
        raise AgentInstallError("Docker is required to validate the generated Compose configuration.")
    probe = command_runner(
        ["docker", "compose", "version"],
        cwd=str(project_root),
        check=False,
        capture_output=True,
        text=True,
    )
    if probe.returncode != 0:
        raise AgentInstallError("Docker Compose v2 is required to apply the stack migration.")
    _validate_migration(command_runner, project_root, contents, updated)
    dropped = sorted(_service_names(contents) - _service_names(updated)) if changed else []
    if dropped:
        _remove_service_containers(project_root, compose_path, name_match.group(1), dropped, command_runner)
    if changed:
        result["backup_root"] = str(_write_compose(project_root, compose_path, updated))
    result["applied"] = True
    return result


def _remove_service_containers(
    project_root: Path, compose_path: Path, project: str, services, command_runner
) -> None:
    """Stop and remove the containers of services the transform drops, before the file loses them.

    A deploy does not remove orphans: a docker-socket-proxy left running would
    stay reachable from the agent on docker_proxy, docker.sock and all, and a
    retired dlux-updater or composer-updater would keep running its old loop.
    Removed while the file still defines them, as Compose can only name a
    service it knows; volumes are kept. On failure nothing is written.
    """
    removal = command_runner(
        ["docker", "compose", "--project-directory", str(project_root), "-p", project,
         "-f", str(compose_path), "rm", "-s", "-f", *services],
        cwd=str(project_root),
        check=False,
        capture_output=True,
        text=True,
    )
    if removal.returncode != 0:
        detail = str(removal.stderr or removal.stdout or "").strip()[:500]
        suffix = f": {detail}" if detail else ""
        noun = "container" if len(services) == 1 else "containers"
        raise AgentInstallError(
            f"Could not remove the {', '.join(services)} {noun}; no project files were changed{suffix}"
        )


def _apply_dev_override_migration(
    project_dir: str,
    *,
    compose_file: str,
    base_file: str,
    apply: bool,
    include_diff: bool,
    command_runner,
) -> Dict[str, Any]:
    project_root, selected_file, compose_path = _selected_compose_path(project_dir, compose_file)
    base_path = (project_root / base_file).resolve()
    if not base_path.is_relative_to(project_root) or not base_path.is_file():
        raise AgentInstallError("The base Compose file must exist inside the project directory.")
    contents = read_stack_text(compose_path)
    name_match = re.search(r"(?m)^name:\s*([A-Za-z0-9_-]+)\s*$", contents)
    if not name_match:
        raise AgentInstallError("Could not determine the generated Compose project name.")
    updated = _transform_dev_init_override(contents, name_match.group(1))
    changed = [str(compose_path.relative_to(project_root))] if updated != contents else []
    result: Dict[str, Any] = {
        "applied": False,
        "files": changed,
        "command": "./start.sh -d" if changed else "",
        "backup_root": "",
        "warnings": [],
    }
    if include_diff and changed:
        result["diff"] = "".join(
            difflib.unified_diff(
                contents.splitlines(keepends=True),
                updated.splitlines(keepends=True),
                fromfile=f"a/{selected_file}",
                tofile=f"b/{selected_file}",
            )
        )
    if not apply:
        return result
    safe_files.ensure_utf8([compose_path])
    if not shutil.which("docker"):
        raise AgentInstallError("Docker is required to validate the generated Compose configuration.")
    probe = command_runner(
        ["docker", "compose", "version"],
        cwd=str(project_root),
        check=False,
        capture_output=True,
        text=True,
    )
    if probe.returncode != 0:
        raise AgentInstallError("Docker Compose v2 is required to apply the dev override migration.")
    _validate_migration(command_runner, project_root, contents, updated, base=base_path)
    if changed:
        result["backup_root"] = str(_write_compose(project_root, compose_path, updated))
    result["applied"] = True
    return result


def enable_agent(
    project_dir: str = ".",
    *,
    compose_file: str = "",
    apply: bool = False,
    allow_unverified_dlux: bool = False,
    include_diff: bool = False,
    command_runner=subprocess.run,
) -> Dict[str, Any]:
    return _apply_stack_migration(
        project_dir,
        compose_file=compose_file,
        transform=_transform_compose,
        redeploy_command=APPLY_COMMAND,
        apply=apply,
        allow_unverified_dlux=allow_unverified_dlux,
        include_diff=include_diff,
        command_runner=command_runner,
    )


def migrate_dlux_init_containers(
    project_dir: str = ".",
    *,
    compose_file: str = "",
    apply: bool = False,
    allow_unverified_dlux: bool = False,
    include_diff: bool = False,
    command_runner=subprocess.run,
) -> Dict[str, Any]:
    """Retire dlux-updater in favour of Compose init containers on worker or celery."""
    _root, _selected, compose_path = _selected_compose_path(project_dir, compose_file)
    host = init_container_host(_service_names(read_stack_text(compose_path)))
    return _apply_stack_migration(
        project_dir,
        compose_file=compose_file,
        transform=_transform_to_init_containers,
        redeploy_command=APPLY_COMMAND,
        apply=apply,
        allow_unverified_dlux=allow_unverified_dlux,
        include_diff=include_diff,
        command_runner=command_runner,
    )


def migrate_dlux_dev_override(
    project_dir: str = ".",
    *,
    compose_file: str = "compose.dev.yml",
    base_file: str = "compose.yml",
    apply: bool = False,
    include_diff: bool = False,
    command_runner=subprocess.run,
) -> Dict[str, Any]:
    """Normalize the development override for the init-container topology."""
    return _apply_dev_override_migration(
        project_dir,
        compose_file=compose_file,
        base_file=base_file,
        apply=apply,
        include_diff=include_diff,
        command_runner=command_runner,
    )


def install_composer_stack(
    project_dir: str = ".",
    *,
    compose_file: str = "",
    apply: bool = False,
    allow_unverified_dlux: bool = False,
    include_diff: bool = False,
    command_runner=subprocess.run,
) -> Dict[str, Any]:
    """Add the hardened Composer trio to a DjangoLux stack that has none.

    Since DjangoLux 1.8.0 the updater hands execution to Composer, so a Composer
    service is required in the deployment, not just on the deploying machine.
    """
    return _apply_stack_migration(
        project_dir,
        compose_file=compose_file,
        transform=_transform_to_installed,
        redeploy_command=APPLY_COMMAND,
        apply=apply,
        allow_unverified_dlux=allow_unverified_dlux,
        include_diff=include_diff,
        command_runner=command_runner,
    )


def enable_executor(
    project_dir: str = ".",
    *,
    compose_file: str = "",
    apply: bool = False,
    allow_unverified_dlux: bool = False,
    include_diff: bool = False,
    command_runner=subprocess.run,
) -> Dict[str, Any]:
    return _apply_stack_migration(
        project_dir,
        compose_file=compose_file,
        transform=_transform_to_hardened,
        redeploy_command=APPLY_COMMAND,
        apply=apply,
        allow_unverified_dlux=allow_unverified_dlux,
        include_diff=include_diff,
        command_runner=command_runner,
    )


def enable_post_start_label(
    project_dir: str = ".",
    *,
    compose_file: str = "",
    apply: bool = False,
    allow_unverified_dlux: bool = False,
    include_diff: bool = False,
    command_runner=subprocess.run,
) -> Dict[str, Any]:
    return _apply_stack_migration(
        project_dir,
        compose_file=compose_file,
        transform=_transform_post_start_to_label,
        redeploy_command=APPLY_COMMAND,
        apply=apply,
        allow_unverified_dlux=allow_unverified_dlux,
        include_diff=include_diff,
        command_runner=command_runner,
    )


# First dlux releases that ship modules old scaffolds used to run from local
# tools/. The migration must only be applied to an image at or above the module
# it needs, or the compose would point at imports the image lacks.
DLUX_PACKAGED_RUNTIME_MIN = (1, 6, 2)
DLUX_SMTP_RELAY_MIN = (1, 7, 0)


class DluxVersion(tuple):
    """(major, minor, patch) that compares as that tuple and keeps the version as
    written (``label``: ``1.17.0b3``), so a message names a prerelease as it runs."""

    label = ""


def version_text(version) -> str:
    """``version`` as a message names it: its ``label`` when it has one, else dotted."""
    return getattr(version, "label", "") or ".".join(map(str, version))


def parse_dlux_version(text):
    """(major, minor, patch) parsed from a `dlux --version` line, or None.

    A ``DluxVersion``: its ``label`` keeps a pre-, post- or dev-release suffix.
    """
    match = re.search(
        r"(\d+)\.(\d+)(?:\.(\d+))?((?:a|b|rc)\d+)?(\.post\d+)?(\.dev\d+)?", str(text or "")
    )
    if not match:
        return None
    version = DluxVersion((int(match.group(1)), int(match.group(2)), int(match.group(3) or 0)))
    version.label = match.group(0)
    return version


def _migrate_dlux_updater_command(contents: str, project_slug: str) -> str:
    """Point existing runtime references at the packaged DjangoLux runtime.

    The supervisor moved into the dlux package. Pre-1.6.2 scaffolds also mounted
    the project's local ``tools/`` package into containers at ``/app/tools``;
    that mount must go once compose commands import ``dlux.updater.supervisor``.
    Existing dlux-updater services get the pre-migration ``dlux_reconcile`` guard
    so a stale pinned release can't wedge the boot chain behind a maintenance
    screen.
    """
    migrated = contents.replace("tools.dlux_runtime_supervisor", "dlux.updater.supervisor")
    migrated = migrated.replace("tools.smtp_relay", "dlux.smtp_relay")
    migrated = _drop_local_tools_mounts(migrated)
    if "  dlux-updater:\n" in migrated and "dlux_reconcile" not in migrated:
        migrated = migrated.replace(
            "python manage.py migrator && exec python manage.py dlux_update_worker",
            "python manage.py dlux_reconcile; python manage.py migrator "
            "&& exec python manage.py dlux_update_worker",
        )
    return migrated


def migrate_dlux_updater(
    project_dir: str = ".",
    *,
    compose_file: str = "",
    apply: bool = False,
    allow_unverified_dlux: bool = False,
    include_diff: bool = False,
    command_runner=subprocess.run,
) -> Dict[str, Any]:
    """Migrate local tools runtime references to the packaged DjangoLux runtime.

    Pure, deployment-safe file transform (idempotent) plus the shared
    validate/backup/write. It is the CALLER's job to confirm the project image
    actually ships the packaged runtime before applying — the compose on a pulled
    deployment has no requirements.txt to read, so the image itself (via ``dlux
    --version``) is the only authoritative signal.
    """
    return _apply_stack_migration(
        project_dir,
        compose_file=compose_file,
        transform=_migrate_dlux_updater_command,
        redeploy_command=APPLY_COMMAND,
        apply=apply,
        allow_unverified_dlux=allow_unverified_dlux,
        include_diff=include_diff,
        command_runner=command_runner,
    )


def normalize_restart_labels(
    project_dir: str = ".",
    *,
    compose_file: str = "",
    apply: bool = False,
    allow_unverified_dlux: bool = False,
    include_diff: bool = False,
    command_runner=subprocess.run,
) -> Dict[str, Any]:
    """Install missing org.dlux.restart labels on generated stack services."""
    return _apply_stack_migration(
        project_dir,
        compose_file=compose_file,
        transform=_ensure_restart_labels,
        redeploy_command=APPLY_COMMAND,
        apply=apply,
        allow_unverified_dlux=allow_unverified_dlux,
        include_diff=include_diff,
        command_runner=command_runner,
    )


def run_enable_agent(args) -> int:
    try:
        result = enable_agent(
            args.project_dir,
            compose_file=args.file or "",
            apply=args.apply,
            allow_unverified_dlux=args.allow_unverified_dlux,
            include_diff=not args.json and not args.apply,
        )
    except AgentInstallError as exc:
        if args.json:
            print(json.dumps({"error": str(exc)}, sort_keys=True))
        else:
            print(f"✖ agent enable: {exc}", file=sys.stderr)
        return 2
    if args.json:
        print(json.dumps(result, sort_keys=True))
        return 0
    mode = "Applied" if result["applied"] else "Dry run"
    files = ", ".join(result["files"]) if result["files"] else "no changes"
    print(f"{mode}: {files}")
    for warning in result["warnings"]:
        print(f"⚠ {warning}")
    if result.get("diff"):
        print(result["diff"], end="" if result["diff"].endswith("\n") else "\n")
    if result["backup_root"]:
        print(f"Preserved originals: {result['backup_root']}")
    if result["command"]:
        print(f"Redeploy once: {result['command']}")
    else:
        print("Agent topology is already enabled.")
    return 0


def run_enable_executor(args) -> int:
    try:
        result = enable_executor(
            args.project_dir,
            compose_file=args.file or "",
            apply=args.apply,
            allow_unverified_dlux=args.allow_unverified_dlux,
            include_diff=not args.json and not args.apply,
        )
    except AgentInstallError as exc:
        if args.json:
            print(json.dumps({"error": str(exc)}, sort_keys=True))
        else:
            print(f"✖ executor enable: {exc}", file=sys.stderr)
        return 2
    if args.json:
        print(json.dumps(result, sort_keys=True))
        return 0
    mode = "Applied" if result["applied"] else "Dry run"
    files = ", ".join(result["files"]) if result["files"] else "no changes"
    print(f"{mode}: {files}")
    for warning in result["warnings"]:
        print(f"⚠ {warning}")
    if result.get("diff"):
        print(result["diff"], end="" if result["diff"].endswith("\n") else "\n")
    if result["backup_root"]:
        print(f"Preserved originals: {result['backup_root']}")
    if result["command"]:
        print(f"Redeploy once: {result['command']}")
    else:
        print("Hardened executor topology is already enabled.")
    return 0


# --- Composer channel switching ---------------------------------------------

#: Only the `debeski/composer:<tag>` lines inside the generated block are moved.
#: Scoped this narrowly on purpose: a channel switch is not a topology change,
#: and rewriting the whole block would drag unrelated drift (networks, the web
#: image, the version label) into an operation the operator asked nothing of.
_COMPOSER_IMAGE_LINE = re.compile(
    r"^(?P<indent>\s*)image:\s*(?P<ref>debeski/composer:[A-Za-z0-9._-]+(?:@sha256:[0-9a-f]{64})?)\s*$",
    re.MULTILINE,
)

#: The resident services a channel switch has to recreate: the two that run the
#: Composer image.
CHANNEL_SWITCH_SERVICES = ("composer-agent", "composer-executor")


def composer_images_in_block(contents: str) -> list:
    """The `debeski/composer:<tag>[@sha256:…]` images the generated block declares."""
    if COMPOSER_AGENT_START not in contents or COMPOSER_AGENT_END not in contents:
        return []
    start = contents.index(COMPOSER_AGENT_START)
    end = contents.index(COMPOSER_AGENT_END, start)
    return [match.group("ref") for match in _COMPOSER_IMAGE_LINE.finditer(contents[start:end])]


def retag_composer_image(contents: str, image: str) -> str:
    """Point every Composer service in the generated block at ``image``."""
    if COMPOSER_AGENT_START not in contents or COMPOSER_AGENT_END not in contents:
        raise AgentInstallError(
            "No generated Composer block found; run './start.sh check --fix' first."
        )
    start = contents.index(COMPOSER_AGENT_START)
    end = contents.index(COMPOSER_AGENT_END, start)
    block = contents[start:end]
    if not _COMPOSER_IMAGE_LINE.search(block):
        raise AgentInstallError(
            "The generated Composer block declares no debeski/composer image to switch."
        )
    rewritten = _COMPOSER_IMAGE_LINE.sub(
        lambda match: f"{match.group('indent')}image: {image}", block
    )
    return contents[:start] + rewritten + contents[end:]


def _refuse_unpinnable(pin) -> None:
    """A release from before digest pinning never reaches the lock or the block."""
    from . import image_pin

    if image_pin.predates_signing(pin.version):
        raise AgentInstallError(image_pin.predates_pinning_refusal(pin.version) + " The project is unchanged.")


def switch_composer_channel(
    project_dir: str = ".",
    *,
    channel: str,
    compose_file: str = "",
    apply: bool = False,
    allow_unverified_dlux: bool = False,
    include_diff: bool = False,
    command_runner=subprocess.run,
    pin=None,
) -> Dict[str, Any]:
    """The one channel-switch operation. Flags, repair and self-update use this.

    Two things move together, and they have to: the persisted channel that the
    wrapper reads before Composer starts, and the image the resident pair runs
    inside the stack. Leaving either behind produces a deployment whose deployer
    and whose agent disagree about which Composer they are — which is exactly the
    state that makes a bug report unreadable.

    Dry-run first, like every other stack migration here. On ``apply`` the
    channel file is written only after the Compose edit validates, so a refused
    edit does not leave the wrapper pointing at an image the stack never adopted.
    """
    from . import channel_config

    channel = channel_config.normalize_channel(channel)
    if pin is not None:
        _refuse_unpinnable(pin)
    # A verified pin (``image_pin.resolve``) replaces the moving tag; the lock is
    # written with the channel so the wrapper follows the same image.
    image = pin.ref if pin is not None else channel_config.image_for_channel(channel)
    result = _apply_stack_migration(
        project_dir,
        compose_file=compose_file,
        transform=lambda contents, _slug: retag_composer_image(contents, image),
        redeploy_command=APPLY_COMMAND,
        apply=apply,
        allow_unverified_dlux=allow_unverified_dlux,
        include_diff=include_diff,
        command_runner=command_runner,
    )
    result["channel"] = channel
    result["image"] = image
    result["channel_file"] = ""
    if not apply:
        return result
    # After the Compose write, so a validation failure above has already raised.
    if pin is not None:
        from . import image_pin

        result["lock_file"] = str(image_pin.write_lock(pin, project_dir))
    path = channel_config.write_channel(channel, project_dir)
    result["channel_file"] = str(path)
    return result


def pin_composer_image(
    project_dir: str = ".",
    *,
    pin,
    compose_file: str = "",
    apply: bool = False,
    include_diff: bool = False,
    command_runner=subprocess.run,
) -> Dict[str, Any]:
    """Point the resident pair at ``pin`` and record it in ``.composer-image``.

    The one place a pin is applied: `update self`, `agent update` and
    `check --fix` all come here. The Compose edit goes first and validates, and
    the lock follows it, so the wrapper never runs an image the stack refused. A
    project without a generated block (a deploying machine, a legacy updater
    stack) only gets the lock. It is a retag inside the block, never a topology
    change, so the DjangoLux bridge readiness gate does not apply.
    """
    from . import image_pin

    _refuse_unpinnable(pin)
    try:
        project_root, _selected, compose_path = _selected_compose_path(project_dir, compose_file)
    except AgentInstallError:
        project_root, declared = Path(project_dir).resolve(), []
    else:
        declared = composer_images_in_block(read_stack_text(compose_path))
    if declared:
        result = _apply_stack_migration(
            project_dir,
            compose_file=compose_file,
            transform=lambda contents, _slug: retag_composer_image(contents, pin.ref),
            redeploy_command=APPLY_COMMAND,
            apply=apply,
            allow_unverified_dlux=True,
            include_diff=include_diff,
            command_runner=command_runner,
        )
    else:
        result = {"applied": False, "files": [], "command": "", "backup_root": "", "warnings": []}
    current = image_pin.read_lock(project_root)
    lock_changed = current is None or current.ref != pin.ref
    result["image"] = pin.ref
    result["lock_file"] = ""
    result["lock_changed"] = lock_changed
    if not apply:
        return result
    if lock_changed:
        result["lock_file"] = str(image_pin.write_lock(pin, project_root))
    result["applied"] = True
    return result
