"""`dlux update`: fetch, stage, activate, restart, health-check, and undo when the stack does not come back healthy."""

from __future__ import annotations

import errno
import json
import shutil
from typing import Callable, List, Optional

from .. import dlux_channel, dlux_key_env, dlux_release_source as release_source, safe_files
from ..dlux_runtime import DluxRuntime, DluxRuntimeError
from .eligibility import _releases_problem, _secrets_key_state, _shadowed_by_image, image_floor_problem, quarantine_message, release_floor
from .outcome import _exclusive, _noop, _stepper, _why, PackageUpdateResult

# Releases kept on the volume besides the active one, so a rollback target is
# always present without the volume growing without bound.
DEFAULT_KEEP_RELEASES = 3


def _published_availability(runtime, channel) -> str:
    """The newest release the last `dlux check` published for ``channel``, or ''."""
    try:
        payload = json.loads(safe_files.read_bounded(runtime.state_dir / "package-available.json"))
    except (OSError, ValueError, RecursionError):
        return ""
    if not isinstance(payload, dict) or not payload.get("available"):
        return ""
    try:
        if dlux_channel.normalize_channel(payload.get("channel")) != dlux_channel.normalize_channel(channel):
            return ""
    except dlux_channel.ChannelError:
        return ""
    return str(payload.get("version") or "")


def _discard(unpacked) -> None:
    """Drop an unpacked copy that will not be staged, so it never fills the volume."""
    if unpacked:
        shutil.rmtree(unpacked, ignore_errors=True)


def prune_releases(runtime: DluxRuntime, keep=DEFAULT_KEEP_RELEASES, protected=()) -> List[str]:
    """Drop the oldest staged releases, never touching a protected one."""
    keep = max(1, int(keep))
    safe = {str(v) for v in protected if v}
    try:
        active = runtime.read_active()
    except DluxRuntimeError:
        active = {}
    if active.get("version"):
        safe.add(active["version"])
    versions = [v for v in runtime.staged_versions() if v not in safe]
    old = versions[: max(0, len(versions) - keep)]
    if not old:
        return []
    try:
        with runtime.releases_folder() as releases:
            for version in old:
                shutil.rmtree(version, ignore_errors=True, dir_fd=releases)
    except DluxRuntimeError:
        return []
    return old


@_exclusive
def apply_package_update(
    runtime: DluxRuntime,
    *,
    restart: Callable[[], tuple],
    health_check: Callable[[], tuple],
    target_version: str = "",
    source=release_source,
    progress: Optional[Callable[[str], None]] = None,
    keep_releases: int = DEFAULT_KEEP_RELEASES,
    workdir=None,
    channel: Optional[str] = None,
    before_swap: Optional[Callable[[], tuple]] = None,
    restart_problem: Optional[Callable[[], str]] = None,
    retry_quarantined: bool = False,
    baked_version: Optional[Callable[[], str]] = None,
    on_step: Optional[Callable[[str, str], None]] = None,
    on_wait: Optional[Callable[[str], None]] = None,
) -> PackageUpdateResult:
    """Fetch, stage, activate, restart, health-check — and undo if unhealthy.

    ``before_swap`` (``() -> (ok, detail)``) runs once the release is resolved
    and is not already active, before anything is staged: the operator CLI's
    pre-update backup. A failure stops the update with nothing changed.

    ``restart_problem`` (``() -> str``, '' when there is none) runs just before
    it: why ``restart`` would be refused. The update stops there too.

    `restart` and `health_check` each return ``(ok, detail)``; a failure's
    ``detail`` says why on its first line. ``on_step`` is told every step as it
    begins, with its message, and ``on_wait`` (by default ``progress``) why nothing
    happens before each wait for PyPI. Without an explicit ``channel`` the deployment's published policy decides which
    releases an unpinned update may pick, exactly as `dlux check` does; an
    unreadable policy reads as stable.

    A release quarantined by an earlier failed update is refused unless
    ``retry_quarantined``; an unpinned update skips it. When a retry stays
    healthy, its quarantine record is set aside (kept, renamed).

    ``baked_version`` (``() -> str``, '' when unknown) reads the DjangoLux baked
    into the project image. A release at or below it is not staged, since the
    supervisor would keep running the image's copy: a named one is refused, an
    unpinned one reports that nothing changed. A release whose image floor the
    image is below is refused too, before the backup.

    The release already active is reported without unpacking it, and an
    unpacked copy that is not staged is removed on every way out.
    """
    say = progress or _noop
    steps: List[str] = []
    step = _stepper(steps, say, on_step)

    def refused_quarantine(version) -> Optional[PackageUpdateResult]:
        if retry_quarantined:
            return None
        message = quarantine_message(runtime, version, refused=True)
        if not message:
            return None
        steps.append("quarantined")
        return PackageUpdateResult(ok=False, version=str(version), message=message, steps=steps)

    def refused_locked(version) -> Optional[PackageUpdateResult]:
        # `dlux update --version` can name an older release, as a rollback does.
        if not dlux_key_env.unopenable(_secrets_key_state(runtime), str(version)):
            return None
        steps.append("refused")
        return PackageUpdateResult(
            ok=False, version=str(version), steps=steps,
            message=f"{dlux_key_env.refusal(str(version))} Nothing was changed.",
        )

    if target_version:
        refused = refused_locked(target_version) or refused_quarantine(target_version)
        if refused:
            return refused

    problem = _releases_problem(runtime)
    if problem:
        return PackageUpdateResult(ok=False, message=problem, steps=steps)
    try:
        current = runtime.read_active()
    except DluxRuntimeError as exc:
        return PackageUpdateResult(ok=False, message=str(exc), steps=steps)

    def already_active(version) -> Optional[PackageUpdateResult]:
        if current.get("version") != version or current.get("source") != "volume":
            return None
        step("already-active")
        return PackageUpdateResult(
            ok=True, version=version, previous_version=version,
            message=f"DjangoLux {version} is already the active release.", steps=steps,
        )

    if target_version:
        active = already_active(target_version)
        if active:
            return active

    try:
        step("resolving", "Resolving the DjangoLux release")
        if channel is None:
            channel, _policy_error = dlux_channel.read_policy(runtime.state_dir)
        extra = {"say": on_wait or say} if source is release_source else {}
        if source is release_source and not target_version:
            if current.get("version"):
                extra["installed"] = current["version"]
            quarantined = runtime.quarantined_versions()
            if quarantined:
                extra["exclude"] = quarantined
            expected = _published_availability(runtime, channel)
            if expected and expected not in quarantined:
                extra["expected"] = expected
        candidate, unpacked = source.obtain(target_version, channel=channel, workdir=workdir, **extra)
    except Exception as exc:
        return PackageUpdateResult(ok=False, message=str(exc), steps=steps)

    early = (
        refused_locked(candidate.version) or refused_quarantine(candidate.version) or already_active(candidate.version)
    )
    if early:
        _discard(unpacked)
        return early

    shadowed = _shadowed_by_image(candidate.version, current, target_version, baked_version, step, steps)
    if shadowed:
        _discard(unpacked)
        return shadowed

    if runtime.quarantined_reason(candidate.version) is not None:
        say(f"Retrying DjangoLux {candidate.version}, quarantined by an earlier failed update")

    floor = release_floor(unpacked)
    if floor and baked_version is not None:
        step("image-floor", "Reading the DjangoLux version baked into the image")
        problem = image_floor_problem(candidate.version, floor, baked_version())
        if problem:
            _discard(unpacked)
            return PackageUpdateResult(ok=False, version=candidate.version, message=problem, steps=steps)

    problem = restart_problem() if restart_problem is not None else ""
    if problem:
        _discard(unpacked)
        steps.append("refused")
        return PackageUpdateResult(
            ok=False, version=candidate.version, message=f"Nothing was changed: {problem}", steps=steps,
        )

    if before_swap is not None:
        step("backing-up", "Taking a pre-update DjangoLux backup")
        backed_up, backup_detail = before_swap()
        if not backed_up:
            _discard(unpacked)
            return PackageUpdateResult(
                ok=False, version=candidate.version,
                message=f"Nothing was changed: {backup_detail}", steps=steps,
            )
        say(backup_detail)

    try:
        step("staging", f"Staging DjangoLux {candidate.version}")
        runtime.stage_release(candidate.version, unpacked, overwrite=True)
        # activate() verifies before it moves the pointer, so a bad artifact
        # never becomes the release the next container start would load.
        step("activating", f"Activating DjangoLux {candidate.version}")
        previous = runtime.activate(candidate.version)
    except (DluxRuntimeError, OSError) as exc:
        _discard(unpacked)
        message = str(exc)
        if isinstance(exc, OSError) and exc.errno in (errno.ENOSPC, errno.EDQUOT):
            message = (f"The DjangoLux runtime volume is full. DjangoLux {candidate.version} is copied there whole before an "
                       "earlier copy goes. Free space on the volume (old releases/, downloads/), then try again.")
        return PackageUpdateResult(ok=False, version=candidate.version, message=message, steps=steps)

    previous_version = previous.get("version", "")

    step("restarting", "Restarting services on the new release")
    restarted, restart_detail = restart()
    healthy, health_detail = (False, restart_detail)
    if restarted:
        step("health-check", "Waiting for services to become healthy")
        healthy, health_detail = health_check()

    if healthy:
        step("pruning")
        prune_releases(runtime, keep_releases, protected=[previous_version])
        try:
            kept = runtime.set_aside_quarantine(candidate.version)
        except OSError as exc:
            say(f"Could not clear the quarantine record of DjangoLux {candidate.version}: {exc}")
        else:
            if kept is not None:
                step("quarantine-cleared",
                     f"Cleared the quarantine of DjangoLux {candidate.version} "
                     f"(record kept as failed/{kept.name})")
        step("done")
        return PackageUpdateResult(
            ok=True, version=candidate.version, previous_version=previous_version,
            message=f"DjangoLux {candidate.version} is active.", steps=steps,
        )

    # -- the branch this whole design exists for ------------------------
    detail = health_detail or restart_detail or ""
    reason = _why(detail, "The updated deployment did not become healthy")
    step("rolling-back", f"Rolling back to {previous_version or 'the image release'}")
    try:
        runtime.restore(previous)
    except (DluxRuntimeError, OSError) as exc:
        return PackageUpdateResult(
            ok=False, version=candidate.version, previous_version=previous_version,
            rolled_back=False, critical=True,
            message=f"{reason} Rollback also failed: {exc}", steps=steps, detail=detail,
        )
    try:
        runtime.quarantine(candidate.version, reason=reason.rstrip("."))
    except (DluxRuntimeError, OSError) as exc:
        # The earlier release is active again: bringing the site back comes first.
        say(f"Could not quarantine DjangoLux {candidate.version}, so it may be offered again: {exc}")

    recovered, recover_detail = restart()
    if recovered:
        step("rollback-health-check", "Waiting for the earlier release to become healthy")
        recovered, recover_detail = health_check()

    if not recovered:
        step("rollback-failed")
        return PackageUpdateResult(
            ok=False, version=candidate.version, previous_version=previous_version,
            rolled_back=True, critical=True,
            message=(f"{reason} The previous release was restored but did not become "
                     f"healthy either: {_why(recover_detail, 'no reason was given')}"),
            steps=steps, detail=f"{detail}\n\nAfter the rollback:\n{recover_detail}".strip(),
        )

    step("rolled-back")
    return PackageUpdateResult(
        ok=False, version=candidate.version, previous_version=previous_version,
        rolled_back=True,
        message=f"{reason} Rolled back to {previous_version or 'the image release'}.",
        steps=steps, detail=detail,
    )
