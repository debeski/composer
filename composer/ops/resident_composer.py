"""The resident Composer's own version: whether its channel publishes a newer one, with its notes, and starting that update."""

from __future__ import annotations

import json
import os
from pathlib import Path

from ..volume_files import reached
from .documents import _trim


def _resident_update_status(runtime=None) -> dict:
    """Is a newer resident Composer published on this project's Composer channel?

    Read-only, and registry-only: the version label on the channel tag against
    the version this process already is. DjangoLux asks this *before* offering
    the update, because being made to type a password only to be told the pair
    is already current is a bad way to learn it.

    Never raises. A registry that cannot be reached is reported as "unknown",
    which the card shows as "could not check" — not as an update, and not as
    being on the latest.
    """
    from .. import channel_config, image_pin, registry
    from ..version import read_composer_version, read_release_manifest
    from ..versions import try_parse

    current = read_composer_version()
    state = channel_config.describe()
    image = state["image"]
    channel = state["channel"]
    # The pin's own tag always carries the running version, so ask the channel.
    if state["pinned"]:
        published = registry.remote_image_version(image) or ""
    else:
        try:
            published = image_pin.channel_version(channel, strict=False)
        except image_pin.PinError:
            published = ""
    known = bool(published)
    here, there = try_parse(current), try_parse(published)
    available = bool(known and here and there and there > here)
    return {
        "version": current,
        "image": image,
        "channel": channel,
        "published_version": published,
        "update_available": available,
        "checked": known,
        "notes": _release_notes(read_release_manifest()),
        "published_notes": _published_notes(published) if available else {},
    }


def _release_notes(manifest) -> dict:
    """What the Updates card shows of a Composer release: summary, highlights, link."""
    from ..watcher import _release_manifest_from_label

    if not isinstance(manifest, dict):
        return {}
    clean = _release_manifest_from_label(json.dumps(manifest)) or {}
    return {key: clean[key] for key in ("version", "summary", "highlights", "release_url") if key in clean}


def _published_notes(version) -> dict:
    """The notes a published Composer release carries in its image label, or ``{}``.

    Every image since 1.7.0 carries its release manifest as a label, so this is
    one registry read of that version's own tag. Never raises.
    """
    from .. import image_pin, registry
    from ..version import RELEASE_MANIFEST_LABEL
    from ..watcher import _release_manifest_from_label

    try:
        labels = registry.remote_image_labels(f"{image_pin.REPOSITORY}:v{version}") or {}
        manifest = _release_manifest_from_label(labels.get(RELEASE_MANIFEST_LABEL)) or {}
    except Exception:
        return {}
    if str(manifest.get("version") or "") != str(version):
        return {}
    return _release_notes(manifest)


def _check_resident(runtime) -> dict:
    """The `agent-check` operation: resident Composer version vs its channel."""
    resident = _resident_update_status(runtime)
    if not resident["checked"]:
        message = (
            f"Composer {resident['version']} is resident. The published version of "
            f"{resident['image']} could not be read, so whether an update exists is unknown."
        )
        level = "warn"
    elif resident["update_available"]:
        message = (
            f"Composer {resident['published_version']} is published on the "
            f"{resident['channel']} channel; {resident['version']} is resident."
        )
        level = "warn"
    elif resident["published_version"] == resident["version"]:
        message = f"Composer {resident['version']} is the {resident['channel']} channel's current version."
        level = "ok"
    else:
        # A pin, or a channel switched after an update, leaves the pair AHEAD of
        # the tag. That is not an update, and saying "current version" for a
        # version the channel does not publish would be false.
        message = (
            f"Composer {resident['version']} is resident; the {resident['channel']} "
            f"channel publishes {resident['published_version']}."
        )
        level = "ok"
    return {
        "exit_code": 0,
        "composer_version": resident["version"],
        "findings": _trim([{"name": "resident-composer", "level": level, "message": message}]),
        "resident": resident,
    }


def _update_resident_pair(runtime, request, self_request_path=None) -> dict:
    """Update composer-agent and composer-executor to the channel's image.

    This operation ends by replacing the very processes that would report it, so
    the executor starts a DETACHED helper from the current image that runs
    `composer agent update` and then writes this run's ack and result itself.
    The pair can be recreated underneath it; the answer still lands.
    """
    from .. import executor_client

    from .. import update_policy

    if not update_policy.allows(update_policy.COMPOSER_UPDATE):
        raise ValueError(update_policy.refusal(update_policy.COMPOSER_UPDATE))
    token = str(request.get("token") or "")
    resident = _resident_update_status(runtime)
    if resident["checked"] and not resident["update_available"]:
        if resident["published_version"] != resident["version"]:
            raise ValueError(
                f"The resident Composer is {resident['version']}, newer than the "
                f"{resident['channel']} channel's {resident['published_version']}; a channel "
                "tag never moves the pair backwards. Nothing to update."
            )
        raise ValueError(
            f"The resident Composer is already {resident['version']}, the current "
            f"version on the {resident['channel']} channel. Nothing to update."
        )
    if not executor_client.executor_configured():
        raise ValueError(
            "Updating the resident Composer needs composer-executor, which this "
            "deployment does not define. Run './start.sh agent update' on the host."
        )
    import uuid

    exit_code, detail = executor_client.run_operation(
        "agent_update", {"token": token}, operation_id=str(uuid.uuid4()),
    )
    if exit_code != 0:
        raise ValueError(detail or f"The resident Composer update could not start (exit {exit_code}).")
    # The helper owns this request now, so take it off the volume: the update
    # recreates THIS container, and the agent that comes up in its place would
    # otherwise find the request still pending and answer it — which is exactly
    # what happened on the first live run, where the new (older) agent replied
    # "does not perform the operation" over a run that was proceeding fine.
    # DjangoLux matches the ack by token and needs no request file to wait.
    try:
        with reached(Path(self_request_path).parent, make=False) as state:
            os.unlink(Path(self_request_path).name, dir_fd=state)
    except OSError:
        pass
    return {"deferred": True}
