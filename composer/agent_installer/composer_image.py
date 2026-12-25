"""Points the resident pair at another Composer image: a release channel or a verified pin, with the channel file and the lock kept in step."""

import re
import subprocess
from pathlib import Path
from typing import Any, Dict

from ..safe_files import read_stack_text
from ..stack_lifecycle import APPLY_COMMAND
from .compose_blocks import AgentInstallError, COMPOSER_AGENT_END, COMPOSER_AGENT_START
from .guarded_apply import _apply_stack_migration, _selected_compose_path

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
    from .. import image_pin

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
    from .. import channel_config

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
        from .. import image_pin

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
    from .. import image_pin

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
