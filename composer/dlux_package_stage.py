"""Handing a verified DjangoLux wheel to a process that has no network.

Two halves of one contract. `composer-agent` is the half with egress, so it
fetches — index, attestation, digest, every trust decision DjangoLux itself
makes — and leaves the wheel in ``downloads/`` on the shared runtime volume.
`composer-executor` is the half with Docker authority, and it is deliberately
kept off every routed network (it sits alone on the ``internal: true``
docker_proxy network); it is handed the version, filename and digest over the
private agent→executor socket and swaps the release in without a single outbound
connection.

The digest travels over the socket rather than in a file beside the wheel on
purpose: `worker` and `celery` mount that volume read-write too, so a record kept
on the volume is a record the planted wheel's author could write. Bytes may come
from the volume; what they must hash to may not.
"""

from __future__ import annotations

import contextlib
import hashlib
import io
import os
import tempfile
from pathlib import Path

from . import dlux_channel, safe_files
from . import dlux_release_source as release_source
from .dlux_runtime import DluxRuntime, DluxRuntimeError
from .volume_files import opened_folder, reached

# Wheels kept in downloads/ besides the one just staged. One spare is enough to
# make a repeat request cheap without the volume growing for ever.
DEFAULT_KEEP_DOWNLOADS = 1


class StagingError(RuntimeError):
    """The release could not be staged, or a staged release is not trustworthy."""


def prune_downloads(runtime: DluxRuntime, keep_filename: str, keep=DEFAULT_KEEP_DOWNLOADS) -> list:
    """Drop older staged wheels, never the one just staged."""
    removed = []
    with contextlib.suppress(OSError), reached(runtime.downloads, make=False) as downloads:
        wheels = [name for name in os.listdir(downloads) if name.endswith(".whl") and name != keep_filename]
        wheels.sort(key=lambda name: os.stat(name, dir_fd=downloads, follow_symlinks=False).st_mtime, reverse=True)
        for name in wheels[max(0, int(keep)):]:
            with contextlib.suppress(OSError):
                os.unlink(name, dir_fd=downloads)
                removed.append(name)
    return removed


def stage_release(runtime_root, target_version="", *, source=release_source, say=None) -> dict:
    """Fetch and verify a release onto the runtime volume. Returns its identity.

    The returned dict is exactly what the executor needs and nothing more:
    ``{version, filename, sha256}``. A release that may not be applied inline is
    refused here rather than on the far side of the socket, where the operator
    reading the error has less context. ``say`` is told before each wait for PyPI.
    """
    runtime = DluxRuntime(runtime_root)
    if not runtime.exists():
        raise StagingError(f"No DjangoLux runtime volume at {runtime.root}.")
    # The agent stages what this deployment is entitled to install. Resolving on
    # the deployment's own channel here — rather than trusting the caller — is
    # what stops a beta reaching a stable deployment through the staging path.
    channel, _policy_error = dlux_channel.read_policy(runtime.state_dir)
    extra = {}
    if not target_version:
        # As `dlux check` and `dlux update` do; the executor would refuse one.
        quarantined = runtime.quarantined_versions()
        if quarantined:
            extra["exclude"] = quarantined
        try:
            running = runtime.read_active().get("version")
        except DluxRuntimeError:
            running = ""
        if running:
            extra["installed"] = running
    # Downloaded and verified in a folder of this process, and only then put on the volume.
    with tempfile.TemporaryDirectory(prefix="composer-dlux-stage-", ignore_cleanup_errors=True) as own:
        try:
            described = source.describe(target_version, channel=channel, workdir=own, say=say, **extra)
        except Exception as exc:
            raise StagingError(str(exc)) from exc
        verified = Path(own) / str(described.get("filename"))
        wheel = verified.read_bytes() if verified.is_file() else None
    if not described.get("inline_safe"):
        raise StagingError(
            described.get("reason")
            or f"DjangoLux {described.get('version')} cannot be applied inline."
        )
    filename = str(described["filename"])
    if wheel is None:
        raise StagingError("The verified wheel was not downloaded.")
    try:
        safe_files.atomic_write_bytes(runtime.downloads / Path(filename).name, wheel)
    except OSError as exc:
        raise StagingError(f"The verified wheel could not be written to the runtime volume: {exc}") from exc
    prune_downloads(runtime, filename)
    # Deliberately just the identity: version, filename, digest. The channel
    # decided WHICH release was resolved; it is not part of what the release IS,
    # and the executor verifies the wheel against this digest rather than
    # re-deciding eligibility. test_dlux_package_stage pins that contract.
    return {
        "version": str(described["version"]),
        "filename": filename,
        "sha256": str(described["sha256"]),
    }


class StagedRelease:
    """A release already on the volume, standing in for `dlux_release_source`.

    `apply_package_update` takes its source as a dependency, so the executor's
    half needs nothing but an ``obtain()`` that reads locally. Every check the
    network path makes still happens: the bytes must hash to the digest the
    socket delivered, and the manifest inside the wheel must claim the version
    that was asked for and declare itself inline-safe.
    """

    def __init__(self, runtime: DluxRuntime, *, filename: str, sha256: str, version: str):
        self.runtime = runtime
        self.filename = str(filename)
        self.sha256 = str(sha256).lower()
        self.version = str(version)

    @property
    def wheel(self) -> Path:
        # The protocol rejects a filename with a path separator; joining only the
        # basename here means a bad name can never escape downloads/ even if a
        # future caller skips that validation.
        return self.runtime.downloads / Path(self.filename).name

    def obtain(self, target_version="", *, channel=None, workdir=None):
        # `channel` is accepted for parity with `dlux_release_source.obtain` and
        # ignored: a staged release is already one exact, verified version.
        version = str(target_version or self.version)
        if version != self.version:
            raise release_source.ReleaseSourceError(
                f"The staged release is DjangoLux {self.version}, not {version}."
            )
        try:
            # Read once: what is checked is what is unpacked, whatever takes its name on the volume meanwhile.
            wheel = safe_files.read_bounded(self.wheel, release_source.MAX_WHEEL_BYTES)
        except OSError as exc:
            raise release_source.ReleaseSourceError(
                f"DjangoLux {self.version} is not staged on the runtime volume."
            ) from exc
        if hashlib.sha256(wheel).hexdigest() != self.sha256:
            raise release_source.ReleaseSourceError(
                "The staged wheel does not match the digest the agent verified."
            )
        candidate = release_source.ReleaseCandidate(
            version=self.version, filename=self.wheel.name, url="", sha256=self.sha256,
        )
        # assess() re-reads the manifest *inside* the wheel: it fails unless the
        # release names this version and declares itself inline-safe.
        release_source.assess(candidate, io.BytesIO(wheel))
        if workdir:
            return candidate, release_source.unpack(io.BytesIO(wheel), Path(workdir) / "unpacked")
        folder = self.runtime.new_staging_folder()
        with opened_folder(folder.parent) as staging:
            return candidate, release_source.unpack(io.BytesIO(wheel), folder, parent=staging)
