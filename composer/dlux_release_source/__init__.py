"""Fetching a DjangoLux release from PyPI, for Composer to stage.

This is the half of the inline updater that talks to the network. It is mirrored
from ``dlux/updater/manifest.py`` on purpose: the trust decisions — which hosts
may serve a download, which digest must match, which repository must have signed
the artifact — are the ones DjangoLux already makes. Moving the code must not
quietly relax them.

Every failure path is closed. If the attestation verifier is unavailable, the
download is refused rather than accepted unverified; an updater that degrades to
"unsigned is fine" when a dependency is missing is worse than no updater.
"""

from .attestation import verify_attestation
from .fetching import CHECK_FOLDER_PREFIX, describe, obtain, WheelMemory
from .pypi_reads import ReleaseCandidate, ReleaseSourceError, RETRY_DELAYS
from .release_index import fetch_index, MAX_INDEX_BYTES, PYPI_SIMPLE_URL
from .release_manifest import _version_at_least, assess, ComposerFloorError, KNOWN_REQUIREMENT_KEYS, normalize_manifest
from .selection import INDEX_RETRY_DELAYS, resolve_candidate, select_candidate
from .wheel_file import download_wheel, MAX_WHEEL_BYTES, read_wheel_manifest, unpack

__all__ = [
    "_version_at_least", "assess", "CHECK_FOLDER_PREFIX", "ComposerFloorError", "describe", "download_wheel",
    "fetch_index", "INDEX_RETRY_DELAYS", "KNOWN_REQUIREMENT_KEYS", "MAX_INDEX_BYTES", "MAX_WHEEL_BYTES", "normalize_manifest", "obtain",
    "PYPI_SIMPLE_URL", "read_wheel_manifest", "ReleaseCandidate", "ReleaseSourceError", "resolve_candidate",
    "RETRY_DELAYS", "select_candidate", "unpack", "verify_attestation", "WheelMemory",
]
