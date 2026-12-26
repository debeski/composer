"""The wheel itself: download against its digest, read the manifest inside it, unpack only the dlux package."""

from __future__ import annotations

import hashlib
import json
import os
import posixpath
import re
import shutil
import time
import urllib.error
import urllib.request
import zipfile
from pathlib import Path, PurePosixPath
from typing import Optional

from .. import safe_files
from ..volume_files import make_folders, new_file, open_folder
from .pypi_reads import _read_bounded, _retrying, _validated_https_url, ReleaseCandidate, ReleaseSourceError, Say

MAX_WHEEL_BYTES = 64 * 1024 * 1024
MANIFEST_PATH = "dlux/release-manifest.json"


def download_wheel(candidate: ReleaseCandidate, destination, *, opener=urllib.request.urlopen,
                   sleep=time.sleep, attempts=None, say: Say = None) -> Path:
    """Download the wheel once, retrying a failed transfer; the digest decides, never a retry."""
    destination = Path(destination)
    destination.parent.mkdir(parents=True, exist_ok=True)
    request = urllib.request.Request(
        candidate.url, headers={"User-Agent": "composer-dlux-updater/1"}
    )

    def read():
        with opener(request, timeout=60) as response:
            _validated_https_url(response.geturl())
            return _read_bounded(response, MAX_WHEEL_BYTES)

    payload = _retrying(read, "Could not download the DjangoLux update wheel", sleep=sleep, attempts=attempts, say=say)
    actual = hashlib.sha256(payload).hexdigest()
    if actual != candidate.sha256:
        raise ReleaseSourceError("The downloaded wheel does not match PyPI's SHA-256 digest.")
    safe_files.atomic_write_bytes(destination, payload)
    return destination


def read_wheel_manifest(wheel_path) -> dict:
    """The release manifest carried inside the wheel."""
    try:
        with zipfile.ZipFile(wheel_path) as archive:
            raw = archive.read(MANIFEST_PATH)
    except (OSError, KeyError, zipfile.BadZipFile) as exc:
        raise ReleaseSourceError("The wheel does not carry a DjangoLux release manifest.") from exc
    try:
        manifest = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError) as exc:
        raise ReleaseSourceError("The wheel's release manifest is not valid JSON.") from exc
    if not isinstance(manifest, dict):
        raise ReleaseSourceError("The wheel's release manifest is not an object.")
    return manifest


#: The most an unpacked release may take; a real one is well under a tenth of it.
MAX_UNPACKED_BYTES = 256 * 1024 * 1024
#: Free space kept beyond the unpacked release, for Composer's status and ack.
UNPACK_SPACE_MARGIN = 16 * 1024 * 1024
_DIST_INFO_RE = re.compile(r"^django_lux-[^/]+\.dist-info$", re.IGNORECASE)


def _allowed_top_level(name: str) -> bool:
    """Only the ``dlux`` package and its own metadata go onto the interpreter path."""
    return name == "dlux" or bool(_DIST_INFO_RE.match(name))


def _free_bytes(path: Path) -> Optional[int]:
    try:
        return shutil.disk_usage(path).free
    except OSError:
        return None


def _member_path(member: zipfile.ZipInfo) -> PurePosixPath:
    return PurePosixPath(posixpath.normpath(member.filename))


def unpack(wheel_path, destination, *, parent: Optional[int] = None) -> Path:
    """Extract a wheel's ``dlux`` package into a fresh directory.

    Refused, with nothing left behind: a path that escapes the target, a
    top-level entry other than ``dlux/`` and its ``django_lux-*.dist-info/`` (a
    ``sitecustomize.py`` beside the package would run in every app process), an
    archive that unpacks to more than ``MAX_UNPACKED_BYTES``, and one the volume
    has no room for, with ``UNPACK_SPACE_MARGIN`` to spare. With ``parent``, the
    descriptor of its folder, ``destination`` is made there, whatever its path leads to.
    """
    destination = Path(destination)
    name = destination if parent is None else destination.name
    if parent is None:
        if destination.exists():
            shutil.rmtree(destination)
        destination.parent.mkdir(parents=True, exist_ok=True)
    os.mkdir(name, dir_fd=parent)
    folder = open_folder(name, parent)
    try:
        with zipfile.ZipFile(wheel_path) as archive:
            members = archive.infolist()
            size = 0
            files = set()
            for member in members:
                relative = _member_path(member)
                if not member.is_dir():
                    if relative in files:
                        raise ReleaseSourceError(f"The wheel lists {member.filename!r} twice.")
                    files.add(relative)
                if relative.is_absolute() or ".." in relative.parts:
                    raise ReleaseSourceError(f"The wheel contains an unsafe path: {member.filename}")
                if not relative.parts or not _allowed_top_level(relative.parts[0]):
                    raise ReleaseSourceError(
                        f"The wheel carries {member.filename!r} outside the dlux package; an "
                        "inline update installs only dlux/ and its .dist-info."
                    )
                size += max(0, int(member.file_size))
            if size > MAX_UNPACKED_BYTES:
                raise ReleaseSourceError(
                    f"The wheel unpacks to {size // (1024 * 1024)} MB, more than the "
                    f"{MAX_UNPACKED_BYTES // (1024 * 1024)} MB a DjangoLux release may take."
                )
            free = _free_bytes(destination)
            if free is not None and free < size + UNPACK_SPACE_MARGIN:
                raise ReleaseSourceError(
                    f"The DjangoLux runtime volume has {free // (1024 * 1024)} MB free; unpacking "
                    f"DjangoLux needs {(size + UNPACK_SPACE_MARGIN) // (1024 * 1024)} MB. Free space "
                    "on the volume (old releases/, downloads/), then try again."
                )
            for member in members:
                names = _member_path(member).parts
                if member.is_dir():
                    os.close(make_folders(folder, names))
                else:
                    with archive.open(member) as data, new_file(folder, names) as unpacked:
                        shutil.copyfileobj(data, unpacked)
        if "dlux" not in os.listdir(folder):
            raise ReleaseSourceError("The wheel does not contain a 'dlux' package.")
    except BaseException:
        shutil.rmtree(name, ignore_errors=True, dir_fd=parent)
        raise
    finally:
        os.close(folder)
    return destination
