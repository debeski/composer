"""The app and DjangoLux versions an image carries in its labels, and how two of them compare."""

import os
from typing import Dict, List, Mapping, Optional, Tuple

from .. import versions

MANIFEST_LABEL = "org.dlux.project.release-manifest"
OCI_VERSION_LABEL = "org.opencontainers.image.version"
BAKED_LABEL_SUFFIX = ".dlux_baked_version"
DIMENSIONS = (("app", "app"), ("dlux", "DjangoLux"))

_GO_NO_VALUE = "<no value>"


def label_versions(labels: Optional[Mapping[str, str]]) -> Dict[str, str]:
    """``{"app": ..., "dlux": ...}`` from image labels; absent keys are unknown."""
    from ..watcher import _release_manifest_from_label

    labels = labels or {}
    found: Dict[str, str] = {}
    override = os.environ.get("COMPOSER_VERSION_LABEL", "").strip()
    baked_keys = sorted(key for key in labels if str(key).endswith(BAKED_LABEL_SUFFIX))
    if override.endswith(BAKED_LABEL_SUFFIX) and override in labels:
        baked_keys.insert(0, override)
    for key in baked_keys:
        value = str(labels.get(key) or "").strip()
        if versions.try_parse(value) is not None:
            found["dlux"] = value
            break
    manifest = _release_manifest_from_label(labels.get(MANIFEST_LABEL)) or {}
    for value in (manifest.get("version"), labels.get(OCI_VERSION_LABEL)):
        value = str(value or "").strip()
        if versions.try_parse(value) is not None:
            found["app"] = value
            break
    return found


def newest(*candidates: Mapping[str, str]) -> Dict[str, str]:
    """Per dimension, the highest version any candidate names."""
    result: Dict[str, str] = {}
    for candidate in candidates:
        for key, _ in DIMENSIONS:
            value = str((candidate or {}).get(key) or "").strip()
            parsed = versions.try_parse(value)
            if parsed is None:
                continue
            current = versions.try_parse(result.get(key))
            if current is None or parsed > current:
                result[key] = value
    return result


def downgrades(target: Mapping[str, str], floor: Mapping[str, str]) -> List[Tuple[str, str, str]]:
    """``(label, target, floor)`` for each dimension the target is older in."""
    found = []
    for key, label in DIMENSIONS:
        wanted, recorded = versions.try_parse(target.get(key)), versions.try_parse(floor.get(key))
        if wanted is not None and recorded is not None and wanted < recorded:
            found.append((label, str(target[key]), str(floor[key])))
    return found


def below_runtime_floor(target: Mapping[str, str], runtime: Mapping[str, str]) -> Optional[str]:
    """Why the target's baked DjangoLux is below the active release's image floor."""
    baked, floor = versions.try_parse(target.get("dlux")), versions.try_parse(runtime.get("floor"))
    if baked is None or floor is None or baked >= floor:
        return None
    return (
        f"DjangoLux {target['dlux']} is below the image floor {runtime['floor']} of the "
        f"active runtime release {runtime.get('active') or '(unknown)'}"
    )


def effective_target(target: Mapping[str, str], runtime: Mapping[str, str]) -> Dict[str, str]:
    """The target's versions with DjangoLux as the release it will run.

    The active runtime release runs instead of the baked package when it is
    newer and the image meets its declared floor. Without a declared floor
    nothing shows the image's supervisor serves it, so the baked version stays.
    """
    result = dict(target)
    baked = versions.try_parse(target.get("dlux"))
    active = versions.try_parse(runtime.get("active"))
    floor = versions.try_parse(runtime.get("floor"))
    if baked is None or active is None or floor is None or active <= baked or baked < floor:
        return result
    result["dlux"] = str(runtime["active"])
    return result
