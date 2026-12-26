"""Why a release may not be offered or applied here: quarantined, older than the image's copy, above the image's floor, or unable to open locked secrets."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Dict

from .. import dlux_key_env, safe_files
from ..dlux_runtime import DluxRuntime, DluxRuntimeError, folders_again, version_sort_key
from ..failure_hints import one_line
from ..versions import try_parse
from .outcome import PackageUpdateResult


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
