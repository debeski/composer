"""Health-gated inline DjangoLux update.

Ties the two halves together: fetch and verify a release
(`dlux_release_source`), stage and activate it on the runtime volume
(`dlux_runtime`), restart the services that run DjangoLux, and only then decide
whether the update stands.

The point of doing this from Composer rather than from inside DjangoLux is this
function's failure branch. When the new release does not come back healthy, the
process that rolls it back is *not* the process that just failed to start — it
is Composer, outside the container. An in-container updater cannot make that
guarantee, which is how a deployment ends up in a restart loop holding a release
it cannot undo.

`restart` and `health_check` are injected so this module stays testable and free
of Docker: the executor passes the real implementations
(`composer restart` and `HealthMonitorMixin.monitor_health`).
"""

from __future__ import annotations

import contextlib
import errno
import functools
import json
import shutil
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, List, Optional

from . import dlux_channel, dlux_key_env, safe_files
from . import dlux_release_source as release_source
from .dlux_runtime import DluxRuntime, DluxRuntimeError, UnusablePointer, folders_again, version_sort_key
from .failure_hints import failure_reason, one_line
from .versions import try_parse

# Releases kept on the volume besides the active one, so a rollback target is
# always present without the volume growing without bound.
DEFAULT_KEEP_RELEASES = 3


@dataclass
class PackageUpdateResult:
    ok: bool
    version: str = ""
    previous_version: str = ""
    rolled_back: bool = False
    # Set when the rollback itself did not come back healthy. The deployment
    # needs an operator; nothing automatic can be trusted to fix it.
    critical: bool = False
    message: str = ""
    steps: List[str] = field(default_factory=list)
    # A failure in full: the services' state and logs. For the terminal and the
    # administrators; not part of ``as_dict``, which goes where anyone may read.
    detail: str = ""

    def as_dict(self) -> dict:
        return {
            "ok": self.ok,
            "version": self.version,
            "previous_version": self.previous_version,
            "rolled_back": self.rolled_back,
            "critical": self.critical,
            "message": self.message,
            "steps": list(self.steps),
        }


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


def _noop(_message: str) -> None:
    return None


def _discard(unpacked) -> None:
    """Drop an unpacked copy that will not be staged, so it never fills the volume."""
    if unpacked:
        shutil.rmtree(unpacked, ignore_errors=True)


def release_floor(unpacked) -> str:
    """``requires.baked_image`` of an unpacked release, or ''."""
    try:
        manifest = json.loads(safe_files.read_bounded(Path(unpacked) / "dlux" / "release-manifest.json"))
    except (OSError, ValueError, TypeError, RecursionError):
        return ""
    return manifest_floor(manifest)


def manifest_floor(manifest) -> str:
    """``requires.baked_image`` of a release manifest, or ''."""
    if not isinstance(manifest, dict):
        return ""
    requires = manifest.get("requires")
    floor = requires.get("baked_image") if isinstance(requires, dict) else None
    return str(floor or manifest.get("image_baseline") or "").strip()


def _shadowed_by_image(version, current, target_version, baked_version, step, steps):
    """The result for a release the image's own copy would keep shadowing, or None.

    DjangoLux's supervisor runs a volume release only when it is strictly newer
    than the copy baked into the project image (`resolve_release`), so staging
    one at or below it would report success for a release that never runs.
    """
    if baked_version is None:
        return None
    step("image-version", "Reading the DjangoLux version baked into the image")
    baked = str(baked_version() or "").strip()
    if not baked or version_sort_key(version) > version_sort_key(baked):
        return None
    if version_sort_key(version) == version_sort_key(baked) and current.get("source") != "volume":
        steps.append("already-active")
        return PackageUpdateResult(
            ok=True, version=baked, previous_version=baked,
            message=f"DjangoLux {baked} is already the active release (baked into the project image).",
            steps=steps,
        )
    if not target_version:
        steps.append("image-is-newer")
        return PackageUpdateResult(
            ok=True, version=current.get("version", "") or baked, previous_version=current.get("version", ""),
            message=(f"The project image bakes DjangoLux {baked}, which is not older than {version}. "
                     "Nothing was changed."),
            steps=steps,
        )
    steps.append("refused")
    if version_sort_key(version) == version_sort_key(baked):
        way = f"Run 'dlux rollback --version {version}' to go back to the image's release."
    else:
        way = f"To run {version}, deploy a project image that bakes {version} or older first."
    return PackageUpdateResult(
        ok=False, version=str(version), previous_version=current.get("version", ""), steps=steps,
        message=(f"DjangoLux {version} would never run: the project image bakes {baked}, and a "
                 f"staged release runs only when it is newer than the image's. {way} "
                 "Nothing was changed."),
    )


def image_floor_problem(version, floor, baked) -> str:
    """Why an image baking ``baked`` cannot run release ``version``, or ''.

    The same reading as DjangoLux's supervisor (``image_floor_problem``): a bare
    version means ``>=`` it, and a compound PEP 440 specifier is kept whole. An
    unknown baked version or an empty floor is not a problem; a floor that cannot
    be read is, because the supervisor holds such a release too.
    """
    from packaging.specifiers import InvalidSpecifier, SpecifierSet

    floor, baked = str(floor or "").strip(), str(baked or "").strip()
    parsed = try_parse(baked)
    if not floor or parsed is None:
        return ""
    text = f">={floor}" if floor[0].isdigit() else floor
    try:
        specifier = SpecifierSet(text, prereleases=True)
    except InvalidSpecifier:
        return f"DjangoLux {version} declares an image floor Composer cannot read ({floor[:80]})."
    if parsed in specifier:
        return ""
    wanted = text[2:] + " or later" if text.startswith(">=") and "," not in text else text
    return (
        f"DjangoLux {version} needs a project image with DjangoLux {wanted}, but this image "
        f"bakes {baked}: the supervisor would keep serving {baked}. Deploy an image that "
        "meets the floor first. Nothing was changed."
    )


QUARANTINE_REASON_LIMIT = 300


def quarantine_message(runtime: DluxRuntime, version, *, refused=False) -> str:
    """Why ``version`` is neither offered nor applied here, or '' when it may be.

    A release lands in ``failed/`` when an update to it was rolled back on this
    deployment. Applying it again would cost another backup, restart and
    rollback, so only an explicit retry does.
    """
    reason = runtime.quarantined_reason(version)
    if reason is None:
        return ""
    reason = one_line(reason) or "no reason was recorded"
    if len(reason) > QUARANTINE_REASON_LIMIT:
        reason = reason[: QUARANTINE_REASON_LIMIT - 1].rstrip() + "…"
    refusal = " Nothing was changed." if refused else ""
    return (
        f"DjangoLux {version} is quarantined: an update to it was rolled back on this "
        f"deployment ({reason}).{refusal} To try it again, run "
        f"'./start.sh dlux update --version {version} --retry-quarantined'."
    )


def _why(detail, otherwise: str) -> str:
    """A failure's reason as a sentence."""
    reason = failure_reason(detail) or otherwise
    return reason if reason.endswith((".", "!", "?", "…")) else f"{reason}."


def _exclusive(operation):
    """Run an update or rollback under the runtime volume's operation lock.

    A second operation is refused at once with nothing changed, rather than
    queued: the first one's outcome may make it pointless or wrong.
    """

    @functools.wraps(operation)
    def run(runtime, *args, **kwargs):
        with contextlib.ExitStack() as held:
            try:
                held.enter_context(runtime.package_operation_lock())
            except DluxRuntimeError as exc:
                return PackageUpdateResult(ok=False, message=str(exc))
            return operation(runtime, *args, **kwargs)

    return run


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
) -> PackageUpdateResult:
    """Fetch, stage, activate, restart, health-check — and undo if unhealthy.

    ``before_swap`` (``() -> (ok, detail)``) runs once the release is resolved
    and is not already active, before anything is staged: the operator CLI's
    pre-update backup. A failure stops the update with nothing changed.

    ``restart_problem`` (``() -> str``, '' when there is none) runs just before
    it: why ``restart`` would be refused. The update stops there too.

    `restart` and `health_check` each return ``(ok, detail)``; a failure's
    ``detail`` says why on its first line. ``on_step`` is told every step as it
    begins, with its message. Without an
    explicit ``channel`` the deployment's published policy decides which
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
        extra = {}
        if source is release_source and not target_version:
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


ROLLBACK_SCHEMA_WARNING = (
    "Rolling back changes code and static files only and never reverses database "
    "migrations. The database keeps the newer release's migrations, so the pre-update "
    "backup no longer matches it: to restore that backup later, update back to its "
    "version first, or restore it with \u201cIgnore database version mismatch\u201d."
)


def _declares_rollback_compatible(manifest):
    if not isinstance(manifest, dict):
        return None
    migrations = manifest.get("migrations")
    value = migrations.get("rollback_compatible") if isinstance(migrations, dict) else None
    if value is None:
        value = manifest.get("rollback_compatible")
    return value if isinstance(value, bool) else None


def rollback_schema_blocker(runtime: DluxRuntime, current: str, target: str) -> str:
    """The staged release that forbids running ``target`` on ``current``'s schema, or ''.

    DjangoLux's rule, on what the volume holds: older code may run on a newer
    schema only when the release being left and every staged release between
    it and the target declare ``migrations.rollback_compatible: true``. An
    empty target is the image's release, below every staged one.
    """
    current_key = version_sort_key(current)
    target_key = version_sort_key(target) if target else (0,)
    span = [
        version for version in runtime.staged_versions()
        if target_key < version_sort_key(version) <= current_key
    ]
    for version in reversed(span):
        try:
            manifest = json.loads(
                safe_files.read_bounded(runtime.release_path(version) / "dlux" / "release-manifest.json")
            )
        except (OSError, ValueError, RecursionError, DluxRuntimeError):
            continue
        if _declares_rollback_compatible(manifest) is False:
            return version
    return ""


def _releases_problem(runtime: DluxRuntime) -> str:
    """Why ``releases/`` cannot be used, or ''; what it holds decides both an update and a rollback."""
    try:
        with runtime.releases_folder() as releases:
            runtime.bring_back(releases)
    except (DluxRuntimeError, OSError) as exc:
        return f"{exc}. Nothing was changed: move it away on the volume, then try again."
    folders_again(runtime.root)
    return ""


def _secrets_key_state(runtime: DluxRuntime) -> Dict[str, object]:
    """What DjangoLux's worker says locks the stored secrets; {} when it says nothing."""
    try:
        return dlux_key_env.read_state(json.loads(
            safe_files.read_bounded(runtime.state_dir / dlux_key_env.STATE_FILE)
        ))
    except (OSError, ValueError, RecursionError):
        return {}


def _stepper(steps, say, on_step):
    """``step(name, message)``: record a step, say it, and tell ``on_step``."""

    def step(name: str, message: str = "") -> None:
        steps.append(name)
        say(message or name)
        if on_step is not None:
            on_step(name, message)

    return step


def _recover_pointer(runtime, problem, *, restart, health_check, step, steps):
    """`dlux rollback` on an unusable ``active.json``: set it aside, serve the image."""
    step("pointer-set-aside",
         f"{problem} Setting it aside and returning to the DjangoLux release baked into the image")
    try:
        kept = runtime.set_aside_pointer()
    except OSError as exc:
        return PackageUpdateResult(ok=False, message=f"{problem} It could not be set aside: {exc}",
                                   steps=steps)
    step("restarting", "Restarting services on the image's release")
    ok, detail = restart()
    if ok:
        step("health-check", "Waiting for services to become healthy")
        ok, detail = health_check()
    where = f" (kept as state/{kept.name})" if kept is not None else ""
    if not ok:
        return PackageUpdateResult(ok=False, critical=True, steps=steps, detail=detail or "",
                                   message=f"The unusable pointer was set aside{where}, but the deployment "
                                           f"did not become healthy: {_why(detail, 'no reason was given')}")
    step("done")
    return PackageUpdateResult(
        ok=True, rolled_back=True, steps=steps,
        message=(f"The unusable runtime pointer was set aside{where}; the DjangoLux release baked "
                 "into the image is running. With no pointer the stack keeps the baked release "
                 "until the next 'dlux update'."),
    )


def _is_the_image_s(wanted: str, known: str, baked_version) -> bool:
    """Does ``wanted`` name the release baked into the image (``known``, or asked for when empty)?"""
    baked = known or (baked_version() if baked_version is not None else "")
    return bool(baked) and version_sort_key(wanted) == version_sort_key(baked)


@_exclusive
def rollback_package_update(
    runtime: DluxRuntime,
    *,
    restart: Callable[[], tuple],
    health_check: Callable[[], tuple],
    progress: Optional[Callable[[str], None]] = None,
    before_swap: Optional[Callable[[], tuple]] = None,
    restart_problem: Optional[Callable[[], str]] = None,
    baked_version: Optional[Callable[[], str]] = None,
    target_version: str = "",
    force: bool = False,
    on_step: Optional[Callable[[str, str], None]] = None,
) -> PackageUpdateResult:
    """Operator-requested rollback below the active release.

    Without ``target_version`` the target is the newest staged release below
    the active one, else the image's release. With it, the target is that
    staged release, which must be below the active one, or the image's release
    when it names the baked version. ``force`` overrides a staged release in
    between whose manifest forbids older code on its schema.

    An unusable ``active.json`` is set aside (kept) and the image's release
    restarted: the operator route out of a pointer nothing else can read.

    ``before_swap`` is the pre-rollback backup, taken before the pointer moves.
    ``restart_problem`` (``() -> str``, ``''`` when there is none) runs before
    it: why ``restart`` would be refused. The rollback stops there too.
    ``baked_version`` (``() -> str``, ``''`` when unknown) reads the DjangoLux
    version baked into the project image; it is called only when a staged
    release is a candidate or a target is named.
    """
    say = progress or _noop
    steps: List[str] = []
    step = _stepper(steps, say, on_step)
    wanted = str(target_version or "").strip()
    problem = _releases_problem(runtime)
    if problem:
        return PackageUpdateResult(ok=False, message=problem, steps=steps)
    try:
        active = runtime.read_active()
    except UnusablePointer as exc:
        if wanted and not _is_the_image_s(wanted, "", baked_version):
            steps.append("refused")
            return PackageUpdateResult(
                ok=False, steps=steps,
                message=f"{exc.problem} From there the only way back is the release baked into the image, not "
                        f"{wanted}: run './start.sh dlux rollback' without --version. Nothing was changed.",
            )
        return _recover_pointer(runtime, exc.problem, restart=restart, health_check=health_check,
                                step=step, steps=steps)
    except DluxRuntimeError as exc:
        return PackageUpdateResult(ok=False, message=str(exc), steps=steps)

    current = active.get("version", "")
    if active.get("source") != "volume":
        # The image's own release is in force, and DjangoLux's supervisor runs a
        # volume release only when it is newer than the image's: there is nothing
        # older to go back to, so take no backup and restart nothing.
        if wanted and not _is_the_image_s(wanted, current, baked_version):
            steps.append("refused")
            return PackageUpdateResult(
                ok=False, version=current, previous_version=current, steps=steps,
                message="The DjangoLux release baked into the project image" + (f" ({current})" if current else "")
                + f" is running, and a rollback cannot go below it, so {wanted} was not used. To run {wanted}, deploy a "
                "project image that has it (WEB_IMAGE). Nothing was changed.",
            )
        steps.append("nothing-to-roll-back")
        return PackageUpdateResult(
            ok=True, version=current, previous_version=current,
            message="Nothing to roll back: the DjangoLux release baked into the project image"
            + (f" ({current})" if current else "") + " is already running. No backup was taken and "
            "nothing was restarted.",
            steps=steps,
        )
    # Strictly below the active release, which is what a rollback means. Taking
    # the newest staged release that merely differs would roll *forward* onto a
    # release the deployment had already stepped back from — the exact shape of
    # a rollback loop.
    targets = [
        version for version in runtime.staged_versions()
        if version_sort_key(version) < version_sort_key(current)
    ]
    baked = ""
    if (targets or wanted) and baked_version is not None:
        say("Reading the DjangoLux version baked into the image")
        baked = baked_version()
        if baked:
            # DjangoLux's supervisor runs a volume release only when it is
            # strictly newer than the baked copy (`resolve_release`). Anything
            # at or below it would be activated and never run: the image's
            # release is the real rollback target then.
            targets = [
                version for version in targets
                if version_sort_key(version) > version_sort_key(baked)
            ]
        else:
            say("Could not read it; choosing among every staged release below the active one")
    if wanted:
        if wanted in targets:
            targets = [wanted]
        elif baked and version_sort_key(wanted) == version_sort_key(baked):
            targets = []
        else:
            offered = ", ".join(targets + ([f"{baked} (the image)"] if baked else ["the image's release"]))
            steps.append("refused")
            return PackageUpdateResult(
                ok=False, previous_version=current, steps=steps,
                message=(f"DjangoLux {wanted} is not a rollback target here. A rollback goes to a "
                         f"staged release below the active {current}, or to the image's release: "
                         f"{offered}. Nothing was changed."),
            )
    chosen = targets[-1] if targets else ""
    blocker = rollback_schema_blocker(runtime, current, chosen)
    if blocker and not force:
        steps.append("refused")
        return PackageUpdateResult(
            ok=False, previous_version=current, steps=steps,
            message=(f"DjangoLux {blocker} declares that older code cannot run on its database "
                     "schema (migrations.rollback_compatible is false). Restore a pre-update "
                     "backup, then roll back with --force. Nothing was changed."),
        )
    key_state = _secrets_key_state(runtime)
    landing = chosen or baked
    if key_state.get("locked") and not landing and baked_version is not None:
        landing = baked_version()
    if dlux_key_env.unopenable(key_state, landing) and not force:
        steps.append("refused")
        return PackageUpdateResult(
            ok=False, previous_version=current, steps=steps,
            message=f"{dlux_key_env.refusal(landing)} Nothing was changed.",
        )
    problem = restart_problem() if restart_problem is not None else ""
    if problem:
        steps.append("refused")
        return PackageUpdateResult(
            ok=False, previous_version=current, message=f"Nothing was changed: {problem}", steps=steps,
        )
    say(ROLLBACK_SCHEMA_WARNING)
    if before_swap is not None:
        step("backing-up", "Taking a pre-rollback DjangoLux backup")
        backed_up, backup_detail = before_swap()
        if not backed_up:
            return PackageUpdateResult(ok=False, previous_version=current,
                                       message=f"Nothing was changed: {backup_detail}",
                                       steps=steps)
        say(backup_detail)

    if not chosen:
        # No staged release that would run below the active one: fall back to
        # the image copy.
        step("restore-image", "Returning to the DjangoLux release baked into the image"
             + (f" ({baked})" if baked else ""))
        try:
            runtime.restore({})
        except (DluxRuntimeError, OSError) as exc:
            return PackageUpdateResult(ok=False, previous_version=current, message=str(exc), steps=steps)
    else:
        step("activating", f"Activating DjangoLux {chosen}")
        try:
            runtime.activate(chosen)
        except (DluxRuntimeError, OSError) as exc:
            return PackageUpdateResult(ok=False, message=str(exc), steps=steps)

    step("restarting", "Restarting services on the earlier release")
    ok, detail = restart()
    if ok:
        step("health-check", "Waiting for services to become healthy")
        ok, detail = health_check()
    if not ok:
        return PackageUpdateResult(ok=False, previous_version=current, critical=True,
                                   message=f"Rollback did not become healthy: {_why(detail, 'no reason was given')}",
                                   steps=steps, detail=detail or "")
    try:
        restored = runtime.read_active().get("version", "")
    except DluxRuntimeError:
        restored = ""
    step("done")
    return PackageUpdateResult(ok=True, version=restored, previous_version=current,
                               rolled_back=True,
                               message=f"Rolled back to {restored or 'the image release'}.",
                               steps=steps)
