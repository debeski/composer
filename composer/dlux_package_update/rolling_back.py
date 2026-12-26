"""`dlux rollback`: choose the release to return to, refuse one the database cannot run on, and recover from an unusable pointer."""

from __future__ import annotations

import json
from typing import Callable, List, Optional

from .. import dlux_key_env, safe_files
from ..dlux_runtime import DluxRuntime, DluxRuntimeError, UnusablePointer, version_sort_key
from .eligibility import _releases_problem, _secrets_key_state
from .outcome import _exclusive, _noop, _stepper, _why, PackageUpdateResult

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
        problem = restart_problem() if restart_problem is not None else ""
        if problem:
            steps.append("refused")
            return PackageUpdateResult(ok=False, message=f"{exc.problem} Nothing was changed: {problem}", steps=steps)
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

    try:
        if not chosen:
            # No staged release that would run below the active one: fall back to
            # the image copy.
            step("restore-image", "Returning to the DjangoLux release baked into the image"
                 + (f" ({baked})" if baked else ""))
            runtime.restore({})
        else:
            step("activating", f"Activating DjangoLux {chosen}")
            runtime.activate(chosen)
    except DluxRuntimeError as exc:
        return PackageUpdateResult(ok=False, message=str(exc), steps=steps)
    except OSError as exc:
        return PackageUpdateResult(
            ok=False, previous_version=current, steps=steps,
            message=f"The runtime volume could not be written, so DjangoLux {current} stays active: {exc}",
        )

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
