"""Hides the project's secrets files from composer-agent, the role that talks to the network, and says which of them it can still read."""

import re
from pathlib import Path
from typing import Any, Dict, List, Mapping

from ..safe_files import read_stack_text
from .compose_blocks import _block_bodies, _generated_block_span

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

    def place_of(volume) -> str:
        """Where the mount lies: over a link inside the project, on what the link leads to."""
        target = str(volume.get("target") or "").rstrip("/")
        return str(Path(target).resolve()) if target.startswith(f"{root}/") else target

    targets = [(place_of(volume), volume) for volume in mounts]
    found = []
    for place in (".env", "secrets/.env", ".secrets/.env"):
        if not (root / place).is_file():
            continue
        inside = str((root / place).resolve())
        over = [entry for entry in targets if inside == entry[0] or inside.startswith(entry[0] + "/")]
        nearest = max(over, key=lambda entry: len(entry[0]), default=("", None))[1]
        if nearest and nearest.get("type") == "bind" and nearest.get("source") != "/dev/null":
            found.append(place)
    return found


def drop_stale_masks(project_dir, compose_files, *, apply=False, environment=None, command_runner=None) -> Dict[str, Any]:
    """Take off the generated covers whose place is gone: with one, Docker cannot start composer-agent."""
    from .. import compose_edit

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
