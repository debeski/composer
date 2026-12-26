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

from .applying import _discard, _published_availability, apply_package_update, prune_releases
from .eligibility import image_floor_problem, manifest_floor, quarantine_message
from .outcome import PackageUpdateResult
from .rolling_back import rollback_package_update

__all__ = [
    "_discard", "_published_availability", "apply_package_update", "image_floor_problem", "manifest_floor",
    "PackageUpdateResult", "prune_releases", "quarantine_message", "rollback_package_update",
]
