"""`dlux check`: resolve and verify the newest release, publish the report DjangoLux reads, and word it for an operator."""

from __future__ import annotations

import sys
from pathlib import Path
from typing import Tuple

from .. import safe_files
from ..dlux_runtime import DluxRuntime, DluxRuntimeError
from ..volume_files import volume_folder
from . import image_version
from .image_version import _once
from .stack_access import _active_files

AVAILABILITY_FILENAME = "package-available.json"


def stack_schema_way_out(message: str, runtime, *, channel=None, baked=None, memory=None, compose_files=None) -> str:
    """A stack schema refusal (``message``) rewritten to name the real way out, or ``""``.

    The release source refuses a release whose stack schema floor the stack is
    below and says to run ``check --fix``; on an old stack ``check --fix`` in
    turn needs a newer DjangoLux. This names what breaks the circle, worked out
    from the release data: the newest release the stack still takes inline,
    then ``check --fix``, then a project image for what no inline release
    reaches (break-it finding #1). ``baked`` (``() -> str``) reads the DjangoLux
    the project image bakes, so no release it is too old for is named; without
    it no release is held back for its image floor. ``compose_files``: the
    active ones, where they are not the default.
    """
    from .. import dlux_upgrade_path as path
    from .. import media_migration, old_dlux, versions

    refusal = path.parse_refusal(message)
    if refusal is None:
        return ""
    try:
        by_hand = media_migration.by_hand_reason(media_migration.inspect(Path("."), compose_files))
    except (OSError, ValueError):
        by_hand = ""
    try:
        running, _verified = installed_release(runtime.read_active() if runtime.exists() else {})
    except Exception:
        running = ""
    if channel is None:
        channel = _resolved_channel(runtime)
    try:
        exclude = runtime.quarantined_versions()
    except Exception:
        exclude = []
    try:
        baked_version = baked() if baked else ""
    except Exception:
        baked_version = ""
    found = path.find_stone(
        running, below=refusal["version"], channel=channel, exclude=exclude, baked=baked_version,
        memory=memory,
    )
    current = versions.try_parse(running)
    if not found.stone and not found.index_error and not by_hand and current is not None and old_dlux.is_old(current.release):
        return f"{refusal['summary']} To get there from DjangoLux {running}, {old_dlux.way_up('.')}."
    return refusal["summary"] + " " + path.update_way_out(
        refused=refusal["version"], needed=refusal["floor"], stamp=refusal["stamp"],
        running=running, by_hand=by_hand, **found._asdict(),
    )


def write_availability(runtime, payload, path=None) -> Path:
    """Publish availability where DjangoLux reads it, atomically."""
    target = Path(path) if path else (runtime.state_dir / AVAILABILITY_FILENAME)
    if path:
        target.parent.mkdir(parents=True, exist_ok=True)
    else:
        volume_folder(target.parent)
    # The state directory is a shared volume: never follow a planted temp-file symlink.
    return safe_files.atomic_write_json(target, payload)


def release_display(manifest) -> dict:
    """The offered release's own notes, for DjangoLux's review dialog.

    Only the display fields leave the verified wheel's manifest. DjangoLux bounds
    them again and keeps the link only when it is that release's own page.
    """
    if not isinstance(manifest, dict):
        return {}
    source = manifest.get("display") if isinstance(manifest.get("display"), dict) else manifest
    display = {key: source[key] for key in ("summary", "release_url") if isinstance(source.get(key), str)}
    highlights = source.get("highlights")
    if isinstance(highlights, list):
        display["highlights"] = [item for item in highlights if isinstance(item, str)]
    return display


def build_availability_payload(target_version="", *, channel=None, runtime=None, state_dir=None,
                               baked=None, memory=None, compose_files=None, say=None) -> dict:
    """Resolve and verify the newest release, as a publishable report.

    A failure becomes a report too, never an exception: DjangoLux showing "could
    not check" is correct, and far better than it showing a stale "up to date"
    after PyPI became unreachable or an attestation stopped verifying.

    Without an explicit ``channel`` the deployment's published policy decides,
    read from ``runtime`` or ``state_dir``; with neither it is stable.
    ``baked`` (``() -> str``) reads the DjangoLux the project image bakes, for the
    stack schema advice (``stack_schema_way_out``); it runs only on a refusal.
    ``compose_files`` are for it too.
    ``memory`` (a ``WheelMemory``) spares an unchanged release its download.
    ``say`` is told before each wait for PyPI.
    """
    from .. import dlux_channel
    from .. import dlux_release_source as source
    from ..dlux_package_update import quarantine_message

    policy_error = ""
    if channel is None:
        if runtime is not None:
            state_dir = runtime.state_dir
        if state_dir is None:
            channel = dlux_channel.STABLE
        else:
            channel, policy_error = dlux_channel.read_policy(state_dir)
    if runtime is None and state_dir is not None:
        # state/ sits in the runtime root, beside failed/.
        runtime = DluxRuntime(Path(state_dir).parent)
    # Releases an update rolled back here: never offered as the newest release,
    # or DjangoLux's Updates card would keep offering what already failed.
    quarantined = runtime.quarantined_versions() if runtime is not None else []
    try:
        described = source.describe(
            target_version, channel=channel, exclude=() if target_version else quarantined,
            memory=memory, say=say,
        )
    except Exception as exc:
        payload = {
            "checked_at": _utc_now(),
            "available": False,
            "version": "",
            "inline_safe": False,
            "channel": channel,
            "reason": "",
            # A policy that could not be read is reported alongside the real
            # failure rather than instead of it: the operator needs to know the
            # check ran on stable because the policy was unreadable, not just
            # that it found nothing.
            "error": " ".join(part for part in (str(exc), policy_error) if part),
            "quarantined": quarantined,
        }
        # DjangoLux 1.17.1 and later word a known refusal from these and drop
        # it once it no longer holds; older releases read only `error`.
        code = getattr(exc, "code", "")
        params = getattr(exc, "params", None)
        if code and isinstance(params, dict):
            payload["error_code"] = code
            payload["error_params"] = dict(params)
        return payload
    inline_safe, reason = described["inline_safe"], described["reason"]
    if not inline_safe and runtime is not None:
        reason = stack_schema_way_out(reason, runtime, channel=channel, baked=baked, memory=memory, compose_files=compose_files) or reason
    behind = "" if inline_safe or runtime is None else _too_old_to_say(described["version"], runtime, baked, compose_files)
    # Only a pinned check can land on one.
    held = quarantine_message(runtime, described["version"]) if runtime is not None else ""
    if held:
        inline_safe, reason = False, held
    return {
        "checked_at": _utc_now(),
        "available": True,
        "version": described["version"],
        "inline_safe": inline_safe,
        "channel": described.get("channel", channel),
        "prerelease": bool(described.get("prerelease")),
        "reason": reason,
        "display": release_display(described.get("manifest")),
        "error": " ".join(part for part in (behind, policy_error) if part),
        "quarantined": quarantined,
    }


def _too_old_to_say(newest: str, runtime, baked, compose_files=None) -> str:
    """The text for a DjangoLux from before 1.16 whose newest release cannot be installed inline, or "".

    Its card keeps ``reason`` to itself and shows a green tick, as if nothing newer
    existed; an ``error`` it prints as it is, and drops the tick. The next one it would take is far
    away, so that is what it is told. DjangoLux 1.16 on has ways of its own.

    ``baked`` reads the image by its tag. A refused update, or a ``pull``, leaves the new image
    under it while the old one still runs, so on a stack that has no ``worker`` yet the version
    DjangoLux recorded counts.
    """
    from .. import old_dlux, versions

    try:
        running, verified = installed_release(runtime.read_active() if runtime.exists() else {})
    except DluxRuntimeError:
        running, verified = "", False
    stays = bool(running) and old_dlux.runs_celery_only(".", compose_files or ())
    if not verified and not stays and baked is not None:
        try:
            running = baked() or running
        except Exception:
            pass
    current, target = versions.try_parse(running), versions.try_parse(newest)
    if current is None or target is None or target <= current or not old_dlux.is_old(current.release):
        return ""
    return old_dlux.card_text(running, newest)


def installed_release(active) -> Tuple[str, bool]:
    """``(version, verified)`` for the active release.

    A volume release is the version on disk. An image activation's ``version``
    is only what DjangoLux last recorded: after the image moves to an older
    DjangoLux it can name a release that is not running, and from the runtime
    volume Composer cannot read the baked package to check.
    """
    if not isinstance(active, dict):
        return "", False
    return str(active.get("version") or ""), active.get("source") == "volume"


def availability_summary(payload: dict, installed: str = "", verified: bool = True) -> str:
    """One line for a successful check, relative to what is installed.

    The payload names the newest release on the channel, which is not an update
    when the deployment already runs it or something newer (a beta, after an
    opt-out). DjangoLux makes the same comparison before offering anything.
    """
    from .. import versions

    latest = str(payload.get("version") or "")
    channel = payload.get("channel") or ""
    if latest and latest in (payload.get("quarantined") or ()):
        return str(payload.get("reason") or f"DjangoLux {latest} is quarantined on this deployment")
    current, candidate = versions.try_parse(installed), versions.try_parse(latest)
    if current is not None and candidate is not None and candidate <= current:
        where = f" on the {channel} channel" if channel else ""
        if not verified:
            return (
                f"DjangoLux {latest} is the newest release{where}; the image's DjangoLux is recorded as "
                f"{installed}, which Composer cannot verify (the Updates card compares with what is running)"
            )
        if candidate == current:
            return f"Up to date: DjangoLux {installed} is the newest release{where}"
        return f"Up to date: DjangoLux {installed} is newer than {latest}, the newest release{where}"
    state = "inline-safe" if payload.get("inline_safe") else "requires an image rebuild"
    channel_note = f", {channel} channel" if channel else ""
    return f"DjangoLux {latest} available ({state}{channel_note})"


def run_availability_check(args, runtime) -> int:
    """`composer dlux check`: resolve, verify and publish. Never activates anything."""
    baked = _once(image_version._baked_version_probe(args))
    payload = build_availability_payload(
        args.version, runtime=runtime, baked=baked, compose_files=_active_files(args),
        say=lambda message: print(f"⟳ {message}", file=sys.stderr, flush=True),
    )
    path = write_availability(runtime, payload, args.availability_file)
    if not payload.get("available"):
        print(f"✖ {payload['error']}", file=sys.stderr)
        print(f"  published to {path}", file=sys.stderr)
        return 1
    installed, verified, pointer_problem = _installed_or_problem(runtime)
    if not installed:
        # No usable pointer: the baked package is what runs, so compare with it
        # and never offer an older release as an update.
        installed = baked()
        verified = bool(installed)
    print(f"✔ {availability_summary(payload, installed, verified)} — published to {path}")
    if not payload.get("inline_safe") and payload.get("reason"):
        print(f"  ↳ {payload['reason']}")
    if payload.get("error"):
        # For an old card it says why there is no update; here the line above did.
        note = payload["error"].replace(_too_old_to_say(payload["version"], runtime, baked, _active_files(args)) or "\0", "").strip()
        if note:
            print(f"  note: {note}", file=sys.stderr)
    skipped = [version for version in payload.get("quarantined") or () if version != payload.get("version")]
    if skipped and not args.version:
        print(
            f"  note: not offered, quarantined after a failed update here: {', '.join(skipped)} "
            "(retry one with 'dlux update --version V --retry-quarantined')",
            file=sys.stderr,
        )
    if pointer_problem:
        print(f"✖ {pointer_problem}", file=sys.stderr)
        return 1
    return 0


def _installed_or_problem(runtime):
    """``(version, verified, problem)``: what is installed, or why the pointer is unusable."""
    if not runtime.exists():
        return "", False, ""
    try:
        version, verified = installed_release(runtime.read_active())
    except DluxRuntimeError as exc:
        return "", False, str(exc)
    return version, verified, ""


def _resolved_channel(runtime) -> str:
    """The published channel for this deployment, or stable when unreadable."""
    from .. import dlux_channel

    channel, _error = dlux_channel.read_policy(runtime.state_dir)
    return channel


def _utc_now() -> str:
    from datetime import datetime, timezone as _tz

    return datetime.now(_tz.utc).isoformat()
