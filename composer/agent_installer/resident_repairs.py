"""Repairs inside a resident block that is already there: the secrets read capability, the retired Docker proxy, the nested role commands and the registry login."""

import re

from ..registry_login import KEYS as REGISTRY_LOGIN_KEYS, REGISTRY_ROLES as REGISTRY_LOGIN_ROLES
from .compose_blocks import (
    _block_bodies, _drop_depends_on_entry, _generated_block_span, _service_block_span, AgentInstallError,
    COMPOSER_AGENT_END, COMPOSER_AGENT_START,
)
from .resident_block import DEPLOYER_READ_CAP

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
RETIRED_DEPLOYER_READ_CAP = "DAC_READ_SEARCH"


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
