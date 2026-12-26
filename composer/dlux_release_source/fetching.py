"""The two whole journeys: `describe` a release without installing it, and `obtain` one verified and unpacked. Also the memory that spares an unchanged release its download."""

from __future__ import annotations

import subprocess
import tempfile
import time
import urllib.error
import urllib.request
from contextlib import contextmanager
from pathlib import Path
from typing import Optional

from .. import dlux_channel
from ..versions import try_parse
from .attestation import verify_attestation
from .pypi_reads import ReleaseCandidate, Say
from .release_manifest import _not_inline_reason, assess, normalize_manifest
from .selection import resolve_candidate
from .wheel_file import download_wheel, read_wheel_manifest, unpack

# `agent_temp` looks for these in containers of older releases.
CHECK_FOLDER_PREFIX = "composer-dlux-check-"


class WheelMemory:
    """Manifests the resident agent read from wheels it has already checked.

    An unchanged release is then not downloaded again on every check. Only the
    raw manifest is kept: what it means for this stack is worked out each time.
    ``verified`` passed the attestation; ``probed`` (the upgrade advice) passed
    only the digest and never answers for it. Held in memory, so a restart
    starts over.
    """

    def __init__(self):
        self.verified = {}
        self.probed = {}

    def clear(self):
        self.verified.clear()
        self.probed.clear()

    @staticmethod
    def key(candidate: ReleaseCandidate) -> tuple:
        return candidate.version, candidate.filename, candidate.sha256


@contextmanager
def _wheel_folder(workdir, prefix):
    """The caller's ``workdir``, kept; or a temporary folder, removed on every way out."""
    if workdir:
        folder = Path(workdir)
        folder.mkdir(parents=True, exist_ok=True)
        yield folder
        return
    with tempfile.TemporaryDirectory(prefix=prefix, ignore_cleanup_errors=True) as own:
        yield Path(own)


def describe(target_version="", *, channel=dlux_channel.STABLE, workdir=None,
             opener=urllib.request.urlopen, runner=subprocess.run, exclude=(),
             installed="", sleep=time.sleep, memory: Optional[WheelMemory] = None, say: Say = None) -> dict:
    """Resolve and inspect the newest (or pinned) release without installing it.

    Downloads and verifies the wheel — the manifest inside it is the only
    authority on `inline_safe`, and a published version number alone cannot say
    whether a release may be applied to the runtime volume. Nothing is unpacked
    and nothing is activated. The wheel is kept only in a caller's ``workdir``.

    With a ``memory``, a release it already verified (same version, file and
    sha256) is neither downloaded nor verified again. A caller with a
    ``workdir`` wants the wheel itself, so it always gets a verified download.

    ``say`` is told in one line why nothing happens, before each wait for PyPI.
    """
    candidate = resolve_candidate(target_version, channel=channel, exclude=exclude,
                                  installed=installed, opener=opener, sleep=sleep, say=say)
    key = WheelMemory.key(candidate)
    raw = memory.verified.get(key) if memory is not None and not workdir else None
    if raw is None:
        with _wheel_folder(workdir, CHECK_FOLDER_PREFIX) as folder:
            wheel = download_wheel(candidate, folder / candidate.filename, opener=opener, sleep=sleep, say=say)
            verify_attestation(candidate, wheel, runner=runner, sleep=sleep, say=say)
            raw = read_wheel_manifest(wheel)
        if memory is not None:
            memory.verified = {key: raw}
    manifest = normalize_manifest(raw, candidate.version)
    inline_safe = manifest["inline_safe"]
    return {
        "version": candidate.version,
        "filename": candidate.filename,
        "sha256": candidate.sha256,
        "channel": dlux_channel.normalize_channel(channel),
        "prerelease": bool(try_parse(candidate.version) and try_parse(candidate.version).is_prerelease),
        "inline_safe": inline_safe,
        "reason": "" if inline_safe else _not_inline_reason(manifest, candidate.version),
        "manifest": manifest,
    }


def obtain(target_version="", *, channel=dlux_channel.STABLE, workdir=None,
           opener=urllib.request.urlopen, runner=subprocess.run,
           expected="", sleep=time.sleep, exclude=(), installed="", say: Say = None) -> tuple:
    """Resolve, verify and unpack a release. Returns ``(candidate, unpacked_dir)``.

    Order matters: attestation and digest are checked before the archive is
    opened, and `inline_safe` before anything is unpacked into place.

    ``expected`` is the newest release a recent check saw; see
    `resolve_candidate` for how a lagging index is handled. ``exclude`` and
    ``installed`` are passed to `select_candidate`.

    Without a ``workdir`` only the unpacked folder is left, for the caller to
    stage or discard. ``say`` as in `describe`.
    """
    candidate = resolve_candidate(target_version, channel=channel, exclude=exclude,
                                  expected=expected, installed=installed, opener=opener, sleep=sleep, say=say)
    with _wheel_folder(workdir, "composer-dlux-wheel-") as folder:
        wheel = download_wheel(candidate, folder / candidate.filename, opener=opener, sleep=sleep, say=say)
        verify_attestation(candidate, wheel, runner=runner, sleep=sleep, say=say)
        assess(candidate, wheel)
        unpacked = unpack(
            wheel, folder / "unpacked" if workdir else tempfile.mkdtemp(prefix="composer-dlux-")
        )
    return candidate, unpacked
