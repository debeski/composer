"""The gates between a pull and a recreate: the target image must not be older than the active version, and must not need newer stack files or a newer Composer than this deployment has."""

from .active_version import ActiveVersionGateMixin
from .image_needs import IMAGE_REQUIREMENTS_SCRIPT, ImageNeedsMixin, STACK_SCHEMA_FLOORS
from .stack_gate import StackGateMixin


class VersionGateMixin(
    ImageNeedsMixin,
    StackGateMixin,
    ActiveVersionGateMixin,
):
    """Preflight guard for deploy update flows (``-u``).

    When wired up (``COMPOSER_ACTIVE_VERSION_FILE`` set), it refuses to recreate
    onto a target image whose version label is OLDER than the deployment's
    currently-active version — the one dangerous move a generic pull-and-restart
    can't undo, because forward-only migrations may already have run against the
    newer schema. Bypass with ``--force``.

    The gate is opt-in and generic: with no active-version source configured it
    is disabled and always passes. Once configured it fails closed: a target
    without a readable version label, or an active version it cannot establish,
    is refused too, since either may hide a downgrade. With no active-version
    file the active version is the running app image's label (what DjangoLux
    runs then); only a stack with no app container at all passes without one.
    ``--force`` is the deliberate override for every refusal.
    """


__all__ = [
    "IMAGE_REQUIREMENTS_SCRIPT", "STACK_SCHEMA_FLOORS", "VersionGateMixin",
]
