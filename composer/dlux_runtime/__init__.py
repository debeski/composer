"""Composer's writer for the DjangoLux runtime volume.

DjangoLux inline updates work by staging a release under
``/opt/dlux-runtime/releases/<version>/`` and pointing ``state/active.json`` at
it; the supervisor baked into the project image puts that directory on
``PYTHONPATH`` at container start. Historically DjangoLux staged and activated
its own releases. This module lets Composer do it instead, so the framework
needs no outbound network access and so the swap is supervised from *outside*
the container being swapped.

`composer-executor` already mounts ``dlux_runtime:/opt/dlux-runtime:rw``, so no
Compose change is required.

**This is a cross-repo contract.** The layout, the ``active.json`` schema and the
generation semantics are DjangoLux's runtime contract (``dlux/contracts/runtime.json``,
printed by ``manage.py dlux_runtime_contract``; the reader is
``dlux/updater/runtime.py``), and ``tests/test_dlux_runtime.py`` checks this module
against it. Do not "improve" them here — a change has to land on both sides, gated
by the contract's ``schema_version`` (``CONTRACT_SCHEMA_VERSION``).
"""

from .activation import _atomic_write, ActivationMixin, UnusablePointer
from .layout import CONTRACT_SCHEMA_VERSION, DluxRuntimeError, folders_again, LayoutMixin, normalize_version, version_sort_key
from .operation_lock import OperationLockMixin, PACKAGE_LOCK_FILENAME, PackageOperationBusy
from .releases import ReleasesMixin


class DluxRuntime(
    LayoutMixin,
    ActivationMixin,
    ReleasesMixin,
    OperationLockMixin,
):
    """Read/write access to one project's DjangoLux runtime volume."""


__all__ = [
    "_atomic_write", "CONTRACT_SCHEMA_VERSION", "DluxRuntime", "DluxRuntimeError", "folders_again",
    "normalize_version", "PACKAGE_LOCK_FILENAME", "PackageOperationBusy", "UnusablePointer", "version_sort_key",
]
