"""When older DjangoLux code may run on a newer schema: DjangoLux's own rollback rule, over every release Composer can read."""

from typing import Dict, List, Mapping, Tuple

from .. import versions
from .deploy_record import read_deployed_image
from .runtime_volume import RUNTIME_ROOT
from .shipped_migrations import group_manifest, merged_known


def _covers(known: Mapping[str, set], migrations) -> bool:
    return all(name in known.get(app, set()) for app, name in migrations)


def rollback_verdict(
    target_dlux: str, left_dlux: str, unknown: List[Tuple[str, str]], releases: List[Mapping[str, object]],
) -> Tuple[bool, str]:
    """``(allowed, why)`` for DjangoLux ``target_dlux`` on a schema newer code migrated.

    ``left_dlux`` is the newest DjangoLux the records and containers name for this
    database ("" when none does), ``unknown`` the database's migrations the target
    does not know, and ``releases`` every DjangoLux release Composer could read:
    ``{"version", "rollback_compatible", "known"}`` (``known`` is None when its
    migrations were not listed). The release being left is ``left_dlux``, or the
    oldest readable release that knows every ``unknown`` migration, whichever is
    newer. It and every readable release after the target up to it must declare
    ``rollback_compatible: true`` (see DjangoLux ``RELEASING.md``).
    """
    target = versions.try_parse(target_dlux)
    if target is None:
        return False, "the target image labels no DjangoLux version"
    readable = {}
    for release in releases:
        parsed = versions.try_parse(release.get("version"))
        if parsed is not None and parsed > target:
            readable.setdefault(str(release["version"]), release)
    left = versions.try_parse(left_dlux)
    if unknown:
        covering = [release for release in readable.values()
                    if release.get("known") is not None and _covers(release["known"], unknown)]
        if not covering:
            return False, "no DjangoLux release Composer can read knows those migrations"
        oldest = min(covering, key=lambda release: versions.parse(release["version"]))
        if left is None or versions.parse(oldest["version"]) > left:
            left_dlux, left = str(oldest["version"]), versions.parse(oldest["version"])
    if left is None or left <= target:
        return False, "the release that migrated this database cannot be named"
    if left_dlux not in readable and not any(versions.parse(v) == left for v in readable):
        return False, f"DjangoLux {left_dlux}'s release manifest cannot be read here"
    crossed = sorted(
        (release for release in readable.values() if versions.parse(release["version"]) <= left),
        key=lambda release: versions.parse(release["version"]),
    )
    refusing = [str(release["version"]) for release in crossed if release.get("rollback_compatible") is not True]
    if refusing:
        return False, (
            f"DjangoLux {', '.join(refusing)} {'does' if len(refusing) == 1 else 'do'} not declare "
            "migrations.rollback_compatible"
        )
    return True, left_dlux


def rollback_warning(target_dlux: str, left_dlux: str) -> str:
    """The warning DjangoLux's own rollback shows for the same move."""
    return (
        f"DjangoLux {target_dlux} now runs on a schema with DjangoLux {left_dlux}'s migrations, which "
        "that release declares compatible with the code before it (migrations.rollback_compatible). "
        "This deploy never reverses database migrations: the database keeps the newer release's "
        "migrations, so a backup taken before that release no longer matches it. To restore that backup "
        "later, update back to its version first, or restore it with “Ignore database version mismatch”."
    )


class RollbackRuleMixin:
    """Collects the DjangoLux releases the rollback rule is judged on."""

    def readable_releases(self, image: str, services: List[str], runtime: Mapping[str, object],
                          unknown: List[Tuple[str, str]]) -> List[Dict[str, object]]:
        """Every DjangoLux release Composer can read for the rollback rule.

        The releases on the runtime volume, failed updates included (their manifests; their
        migrations too when ``unknown`` needs them), and the images this deployment ran:
        the records' images and the app containers' images, when they are local.
        """
        releases: List[Dict[str, object]] = []
        manifests = runtime.get("manifests") or {}
        volume = getattr(self, "guard_volume", "") or ""
        listed: Dict[str, Dict[str, set]] = {}
        if unknown and manifests and volume:
            from ..dlux_runtime_access import self_image

            roots = tuple(f"{RUNTIME_ROOT}/{name}" for name in manifests)
            for group in self.scan_migrations(self_image(self.run_command), roots, volume, only=True) or []:
                listed["/".join(group["root"].rsplit("/", 2)[-2:])] = group["known"]
        for name, entry in manifests.items():
            releases.append({**entry, "known": listed.get(name) if unknown else None})
        candidates: List[str] = []
        for recorded in (read_deployed_image(), runtime.get("record_image") or {}):
            for key in ("image_id", "image"):
                if recorded.get(key) and recorded[key] not in candidates:
                    candidates.append(recorded[key])
        candidates += [ref for ref in self.deployed_app_images(services) if ref not in candidates]
        target_id = self._image_id(image)
        for ref in candidates[:6]:
            if target_id and self._image_id(ref) == target_id:
                continue
            if self.image_labels(ref) is None:
                continue
            groups = self.scan_migrations(ref)
            manifest = group_manifest(groups or [])
            if manifest:
                releases.append({**manifest, "known": merged_known(groups)[0]})
        return releases
