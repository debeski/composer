"""What a release manifest means for this stack: its schema, its floors on Composer and on the stack schema, and whether it may be installed inline."""

from __future__ import annotations

from .. import stack_schema
from ..version import read_composer_version
from ..versions import at_least
from .pypi_reads import ReleaseCandidate, ReleaseSourceError
from .wheel_file import read_wheel_manifest

SAFE_INLINE_EFFECTS = frozenset({"none", "state_only", "additive"})
# Fails closed: a requirement this Composer cannot evaluate refuses the release
# rather than ignoring the constraint. That is why every key DjangoLux may
# publish has to be listed here — `migration_baseline` was added by DjangoLux
# 1.8.14, and until it appeared here every Composer rejected that manifest
# outright. `migration_baseline` is informational to Composer (DjangoLux uses it
# to warn that an update spans migrations an intermediate release introduced);
# recognising it is what makes the release installable at all. `stack_schema`
# (DjangoLux 1.16) is the stack schema stamp the release needs: below it the
# release is not installed inline, because `check --fix` migrates a stack and an
# inline update cannot.
KNOWN_REQUIREMENT_KEYS = frozenset({
    "baked_image", "updater_schema", "services", "migration_baseline", "stack_schema",
})


class ComposerFloorError(ReleaseSourceError):
    """The release needs a newer Composer than the one running.

    Its text stays the English sentence older DjangoLux releases read; ``code``
    and ``params`` let DjangoLux word it in the reader's language and drop it
    once the resident Composer meets ``requires``.
    """

    code = "composer_floor"

    def __init__(self, release: str, requires: str, running: str):
        self.params = {"release": str(release), "requires": str(requires), "running": str(running)}
        super().__init__(
            f"DjangoLux {release} requires Composer {requires}; "
            f"this deployment is running {running}."
        )


def _version_at_least(current, requirement) -> bool:
    """PEP 440 comparison against a ``">=X.Y.Z"`` floor.

    The regex this replaced read the leading release segment, so a Composer
    running ``1.3.14b1`` satisfied ``>=1.3.14`` — it would have installed a
    DjangoLux release that needs a fix its own beta predates.
    """
    return at_least(current, requirement)


def normalize_manifest(manifest, expected_version) -> dict:
    if not isinstance(manifest, dict):
        raise ReleaseSourceError("The release manifest is not an object.")
    if str(manifest.get("version") or "").strip() != expected_version:
        raise ReleaseSourceError(
            f"The wheel for {expected_version} declares version "
            f"{manifest.get('version') or 'unknown'}."
        )

    schema = manifest.get("schema_version")
    if schema == 1:
        if not isinstance(manifest.get("inline_safe"), bool):
            raise ReleaseSourceError("The release manifest does not declare inline_safe.")
        return dict(manifest)
    if schema != 2:
        raise ReleaseSourceError("The release manifest schema is not supported.")

    requires = manifest.get("requires")
    if not isinstance(requires, dict):
        raise ReleaseSourceError("The release manifest has invalid requirements.")
    unknown = set(requires) - KNOWN_REQUIREMENT_KEYS
    if unknown:
        raise ReleaseSourceError(
            "The release manifest declares unsupported requirements: "
            + ", ".join(sorted(unknown))
            + "."
        )
    services = requires.get("services") or {}
    if not isinstance(services, dict) or any(
        not isinstance(name, str) or not isinstance(spec, str)
        for name, spec in services.items()
    ):
        raise ReleaseSourceError("The release manifest has invalid service requirements.")
    unsupported_services = set(services) - {"composer"}
    if unsupported_services:
        raise ReleaseSourceError(
            "Composer cannot verify required services: "
            + ", ".join(sorted(unsupported_services))
            + "."
        )
    composer_requirement = services.get("composer")
    composer_version = read_composer_version()
    if composer_requirement and not _version_at_least(composer_version, composer_requirement):
        raise ComposerFloorError(expected_version, composer_requirement, composer_version)

    stack_floor = _stack_schema_floor(requires.get("stack_schema"))

    migrations = manifest.get("migrations")
    install = manifest.get("install")
    if not isinstance(migrations, dict) or not isinstance(install, dict):
        raise ReleaseSourceError("The release manifest has invalid install policy.")
    effect = migrations.get("effect")
    rollback_compatible = migrations.get("rollback_compatible")
    inline = install.get("inline")
    if effect not in {"none", "state_only", "additive", "altering", "destructive"}:
        raise ReleaseSourceError("The release manifest has an invalid migration effect.")
    if not isinstance(rollback_compatible, bool):
        raise ReleaseSourceError("The release manifest must state rollback compatibility.")
    if inline not in {"allowed", "forbidden"}:
        raise ReleaseSourceError("The release manifest has an invalid inline install policy.")

    normalized = dict(manifest)
    normalized["inline_safe"] = bool(
        inline == "allowed"
        and effect in SAFE_INLINE_EFFECTS
        and rollback_compatible
    )
    normalized["required_services"] = dict(services)
    if stack_floor is not None:
        normalized["minimum_stack_schema"] = stack_floor
        stamp = stack_schema.deployment_schema()
        if stamp is None or stamp < stack_floor:
            normalized["inline_safe"] = False
            on = f"this stack is on {stamp}" if stamp is not None else "this stack is unstamped"
            then = "first" if inline == "allowed" else "then rebuild the project image"
            normalized["stack_schema_reason"] = (
                f"DjangoLux {expected_version} needs stack schema {stack_floor} ({on}): run "
                f"'./start.sh check --fix' with Composer 1.10 or later, {then}."
            )
    return normalized


def _stack_schema_floor(value):
    """``">=N"`` (or a bare N) as an integer, or None when not required."""
    if value is None:
        return None
    try:
        floor = int(str(value).strip().lstrip(">=").strip())
    except ValueError as exc:
        raise ReleaseSourceError("The release manifest has an invalid stack schema requirement.") from exc
    if floor < 1:
        raise ReleaseSourceError("The release manifest has an invalid stack schema requirement.")
    return floor


def _not_inline_reason(manifest, version) -> str:
    return manifest.get("stack_schema_reason") or (
        f"DjangoLux {version} requires a project image rebuild."
    )


def assess(candidate: ReleaseCandidate, wheel_path) -> dict:
    """Decide whether this wheel may be applied inline.

    `inline_safe` is the release's own declaration; Composer honours it rather
    than second-guessing it. A release that requires an image rebuild is refused
    here, exactly as DjangoLux refuses it today.
    """
    manifest = normalize_manifest(read_wheel_manifest(wheel_path), candidate.version)
    if manifest.get("stack_schema_reason"):
        raise ReleaseSourceError(manifest["stack_schema_reason"])
    if not manifest["inline_safe"]:
        raise ReleaseSourceError(
            f"DjangoLux {candidate.version} requires a project image rebuild "
            "(inline_safe is false); it cannot be applied to the runtime volume."
        )
    return manifest
