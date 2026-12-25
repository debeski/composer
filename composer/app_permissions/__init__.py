"""Group access to app data for DjangoLux images that run as a non-root uid.

DjangoLux images run as uid 10001 with primary group 0 (root): the
``permissions`` block of DjangoLux's runtime contract, and its
``dlux.mount_access`` gate, which this module mirrors. Data written while the
stack ran as root is ``root:root`` with directories at 0755, so that app could
read it but not create, delete or rename anything in it.

Composer grants what the app needs through group 0 and changes nothing else:

- Only modes change. The group changes only on an entry whose group is neither
  0 nor the app's, such as a file copied in from a workstation.
- Nothing is moved, renamed, deleted or rewritten; contents and mtimes stay.
  The one file Composer adds is ``.composer-keep`` in a named volume that is
  still empty after its containers were created (see ``KEEP_NAME``).
- Symlinks are never followed, other filesystems are not entered, and a regular
  file with more than one hard link is reported, never changed.
- Every change is recorded in a manifest under
  ``.xclude/composer-check/<UTC>/app-permissions/``;
  ``composer app-permissions revert <manifest>`` restores the previous modes.

Root ignores these bits, so a granted tree still works for the previous root
image, and the grant can run while the stack serves.

What the app needs per entry, on a mount any app service writes: directories
``rwx``; files ``r``; files on a ``logs`` mount ``rw`` (a log handler appends
and rotates). On the runtime volume the app writes only into the top-level
directories and the ``state/`` tree (``rwx`` directories); it replaces a file
there by renaming a new one over it, never by writing into it, so every file
needs only ``r``, and installed releases are only read. On a mount every app
service reads only: directories ``r-x``, files ``r``. DjangoLux's
``dlux.mount_access`` applies the same rule.

The walk runs in a short-lived container from Composer's own image with only
the capabilities it needs (none for a scan beyond reading) and no network: the
CLI and the executor reach named volumes only through Docker.
"""

from .access_rule import (
    APP_GID, APP_UID, needs, parse_user, planned, share_runtime_dirs, SHARED_FILE_MODE, SHARED_UMASK,
)
from .app_containers import image_identity, missing_app_containers, restart_refused
from .app_mounts import app_image, app_services, discover_targets, service_image, Target
from .data_walk import _LazyManifest, KEEP_NAME, process_target, QUICK_DEPTH, revert_target, SIBLING_MANIFEST
from .grant import ensure_for_image, run_cli
from .sibling_run import MANIFEST_NAME, PermissionsError, run, sibling_command, SIBLING_ROOT, WALK_LABEL
from .walk_report import examples, host_commands, refusal, totals

__all__ = [
    "_LazyManifest", "APP_GID", "app_image", "app_services", "APP_UID", "discover_targets", "ensure_for_image",
    "examples", "host_commands", "image_identity", "KEEP_NAME", "MANIFEST_NAME", "missing_app_containers", "needs",
    "parse_user", "PermissionsError", "planned", "process_target", "QUICK_DEPTH", "refusal", "restart_refused",
    "revert_target", "run", "run_cli", "service_image", "share_runtime_dirs", "SHARED_FILE_MODE", "SHARED_UMASK",
    "sibling_command", "SIBLING_MANIFEST", "SIBLING_ROOT", "Target", "totals", "WALK_LABEL",
]
