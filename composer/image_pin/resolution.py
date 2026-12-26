"""Which pin the channel should run now: what its tag advertises, when a pin may move, and applying the answer to the lock and the Compose block."""

from __future__ import annotations

import os
from dataclasses import dataclass
from typing import Optional

from .. import channel_config, registry, versions
from .pin_lock import DIGEST_RE, Pin, PinError, read_lock, REPOSITORY
from .signed_statement import verified_pin

#: The environment form of `--allow-unverified-composer`, which the wrapper forwards.
ALLOW_UNVERIFIED_ENV = "COMPOSER_ALLOW_UNVERIFIED_COMPOSER"


def allow_unverified_from_env(env=None) -> bool:
    env = os.environ if env is None else env
    return str(env.get(ALLOW_UNVERIFIED_ENV) or "").strip().lower() in {"1", "true", "yes"}


# --- resolving ----------------------------------------------------------------


@dataclass(frozen=True)
class Resolution:
    """What the channel asks for. ``pin`` is None when there is none yet and none to take."""

    pin: Optional[Pin]
    current: Optional[Pin]
    changed: bool
    note: str = ""


#: The first release whose GitHub Release carries a signed digest statement.
#: It is also the first that can run a pinned stack: an older one has no
#: ``org.dlux.composer.image-pin`` label, cannot read a digest-pinned block and
#: never moves a pin, so the wrapper would run it from the lock for good.
SIGNED_SINCE = "1.11.0b1"


def predates_signing(version: str) -> bool:
    return versions.parse(version) < versions.parse(SIGNED_SINCE)


#: What to do instead of pinning a release from before `SIGNED_SINCE`.
PREDATES_PINNING_WAY_OUT = (
    "Stay on the beta channel until the stable channel publishes Composer 1.11.0 or later, then run "
    "'./start.sh check --stable'."
)


def predates_pinning_refusal(version: str, channel: str = "") -> str:
    """Why ``version`` is never pinned, and what to do instead."""
    where = f"the {channel} channel's newest release, " if channel else ""
    return (
        f"Composer {version} ({where}from before {SIGNED_SINCE}) cannot run a pinned stack: it predates "
        "signed releases and digest pinning, so it can neither read the pinned Composer block nor move "
        "the pin again, and the wrapper would keep running it from .composer-image. No flag pins it, "
        f"--allow-unverified-composer included. {PREDATES_PINNING_WAY_OUT}"
    )


def channel_version(channel: str, *, label_reader=None, strict: bool = True) -> str:
    """The version the channel's tag(s) advertise. Untrusted: it only picks what to verify.

    The channel's own tag must answer. ``latest`` alone must not stand for the beta
    channel: a registry that failed for a moment would move a server back.
    ``strict`` refuses a prerelease on the stable channel, which pinning needs;
    a status display passes ``False`` and shows what the tag says.
    """
    label_reader = label_reader or registry.remote_image_version
    channel = channel_config.normalize_channel(channel)
    tags = ["beta", "latest"] if channel == channel_config.BETA else ["latest"]
    seen = {}
    for tag in tags:
        for _attempt in range(2):
            value = str(label_reader(f"{REPOSITORY}:{tag}") or "").strip()
            if versions.try_parse(value) is not None:
                seen[tag] = value
                break
    if tags[0] not in seen:
        raise PinError(
            f"The published version of the {channel} Composer channel could not be read from the registry.",
            unavailable=True,
        )
    newest = max(seen.values(), key=versions.parse)
    if strict and channel == channel_config.STABLE and versions.is_prerelease(newest):
        raise PinError(f"{REPOSITORY}:latest advertises the prerelease {newest}; the stable channel refuses it.")
    return newest


def _unverified_pin(version: str, *, digest_reader=None) -> Pin:
    digest, reason = (digest_reader or registry.tag_digest)(f"{REPOSITORY}:v{version}")
    if not digest or not DIGEST_RE.match(str(digest)):
        raise PinError(
            f"The registry digest of {REPOSITORY}:v{version} could not be read ({reason or 'unknown'}).",
            unavailable=True,
        )
    return Pin(version=version, digest=str(digest), verified=False)


def _keep(current: Optional[Pin], note: str) -> Resolution:
    return Resolution(pin=current, current=current, changed=False, note=note)


def _order(version: str, baseline: Optional[str]) -> Optional[int]:
    """-1, 0 or 1 for ``version`` against ``baseline``; None when there is no usable baseline."""
    other = versions.try_parse(baseline)
    if other is None:
        return None
    mine = versions.parse(version)
    return (mine > other) - (mine < other)


def resolve(
    channel: str,
    *,
    current: Optional[Pin] = None,
    running: Optional[str] = None,
    allow_downgrade: bool = False,
    allow_unverified: bool = False,
    label_reader=None,
    pin_reader=None,
    digest_reader=None,
) -> Resolution:
    """The pin the channel should run now, or `PinError`.

    A pin moves only when there is something to move to. The baseline is the
    current pin, or, before the first pin, the Composer doing the update
    (``running``):

    - **Newer than the baseline:** a real update. It must verify, and it fails
      closed. Only ``allow_unverified`` turns an unreachable GitHub or Sigstore
      into the release tag's registry digest. A failed signature is never
      accepted.
    - **The baseline itself:** the current pin stays. Before the first pin, the
      release is pinned when it verifies. If it cannot be verified yet, nothing
      changes and the note says why; a forged statement still fails.
    - **Older than the baseline:** nothing to update; a channel tag never moves
      a pin backwards. ``allow_downgrade`` (an explicit switch or
      ``--allow-downgrade``) asks for that move, and it must then verify.
    - **An unreadable channel:** nothing changes, except for an explicit move,
      which fails.

    A release before `SIGNED_SINCE` is never pinned, verified or not: it
    cannot run a pinned stack (`predates_pinning_refusal`). Moving away from a
    lock that names one is an ordinary update.
    """
    try:
        version = channel_version(channel, label_reader=label_reader)
    except PinError as exc:
        if exc.unavailable and not allow_downgrade:
            return _keep(current, f"{exc} The Composer pin is unchanged.")
        raise
    if current is not None and current.version == version:
        return _keep(current, f"Composer {current.short} is already the {channel} channel's release.")
    order = _order(version, current.version if current is not None else running)
    if order is not None and order < 0 and not allow_downgrade:
        if current is not None:
            note = (f"The {channel} channel advertises Composer {version}, older than the pinned "
                    f"{current.version}; a channel tag never moves a pin backwards. Nothing to update.")
        else:
            note = (f"This Composer ({running}) is newer than the {channel} channel's newest release "
                    f"({version}); nothing to pin.")
        return _keep(current, note)
    required = allow_downgrade or order is None or order > 0
    if predates_signing(version):
        refusal = predates_pinning_refusal(version, channel)
        if required:
            raise PinError(refusal, way_out=PREDATES_PINNING_WAY_OUT)
        return _keep(current, f"{refusal} Nothing changed.")
    try:
        pin = (pin_reader or verified_pin)(version)
    except PinError as exc:
        failure = exc
    else:
        return Resolution(pin=pin, current=current, changed=_moved(pin, current))
    if failure.unavailable and allow_unverified:
        pin = _unverified_pin(version, digest_reader=digest_reader)
        return Resolution(pin=pin, current=current, changed=_moved(pin, current), note=(
            f"UNVERIFIED: {failure} Pinned the registry's digest for {pin.tag} because "
            "--allow-unverified-composer was given."
        ))
    if required or not failure.unavailable:
        raise failure
    return _keep(current, f"Composer {version} could not be pinned yet: {failure} Nothing changed.")


def _moved(pin: Pin, current: Optional[Pin]) -> bool:
    return current is None or pin.ref != current.ref


def update_pin(
    project_dir=".",
    *,
    compose_file: str = "",
    allow_downgrade: bool = False,
    allow_unverified: bool = False,
    env=None,
    resolver=None,
    running: Optional[str] = None,
):
    """Resolve the channel's signed release and apply it to the lock and the block.

    Returns ``(resolution, outcome)``; ``outcome`` is ``pin_composer_image``'s
    result, or empty when there is no pin to apply. Raises `PinError`, or `AgentInstallError` when the Compose edit is
    refused. An explicit ``COMPOSER_SELF_IMAGE`` is the operator's own pin, so
    nothing is resolved over it.
    """
    from ..agent_installer import pin_composer_image

    env = os.environ if env is None else env
    if str(env.get("COMPOSER_SELF_IMAGE") or "").strip():
        raise PinError("COMPOSER_SELF_IMAGE pins the Composer image explicitly; unset it to follow the channel.")
    if running is None:
        from ..version import read_composer_version

        running = read_composer_version()
    channel = channel_config.read_channel(project_dir)
    resolution = (resolver or resolve)(
        channel,
        current=read_lock(project_dir),
        running=running,
        allow_downgrade=allow_downgrade,
        allow_unverified=allow_unverified or allow_unverified_from_env(env),
    )
    if resolution.pin is None:
        return resolution, {"applied": False, "files": [], "command": "", "lock_changed": False}
    outcome = pin_composer_image(project_dir, pin=resolution.pin, compose_file=compose_file, apply=True)
    return resolution, outcome
