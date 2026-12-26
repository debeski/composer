"""A pinned Composer reference and the `.composer-image` file that holds it, read by the same rule as both wrappers."""

from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path
from typing import Optional

from .. import channel_config, versions
from ..safe_files import rewrite_stack_file

LOCK_FILENAME = ".composer-image"
REPOSITORY = channel_config.IMAGE_REPOSITORY

_TAG = r"v\d+(?:\.\d+){1,2}(?:(?:a|b|rc)\d+)?"
_DIGEST = r"sha256:[0-9a-f]{64}"
PINNED_REF = re.compile(rf"^{re.escape(REPOSITORY)}:(?P<tag>{_TAG})@(?P<digest>{_DIGEST})$")
DIGEST_RE = re.compile(rf"^{_DIGEST}$")


class PinError(RuntimeError):
    """A pin could not be resolved. ``unavailable`` marks a reachability problem.

    ``way_out`` says what to do instead, when the refusal is not one a retry or
    `--allow-unverified-composer` can change.
    """

    def __init__(self, message: str, *, unavailable: bool = False, way_out: str = ""):
        super().__init__(message)
        self.unavailable = unavailable
        self.way_out = way_out


@dataclass(frozen=True)
class Pin:
    version: str
    digest: str
    verified: bool = True

    @property
    def tag(self) -> str:
        return f"v{self.version}"

    @property
    def ref(self) -> str:
        return f"{REPOSITORY}:{self.tag}@{self.digest}"

    @property
    def prerelease(self) -> bool:
        return versions.is_prerelease(self.version)

    @property
    def short(self) -> str:
        return f"{self.version} ({self.digest[:19]}…)"


def parse_ref(text) -> Optional[Pin]:
    """The pin a ``debeski/composer:vX@sha256:…`` reference names, or ``None``."""
    match = PINNED_REF.match(str(text or "").strip())
    if not match:
        return None
    return Pin(version=match.group("tag")[1:], digest=match.group("digest"))


def lock_file(project_dir=".") -> Path:
    return Path(project_dir) / LOCK_FILENAME


#: What the wrappers strip from the ends of the lock's line (bash and PowerShell alike).
_LOCK_BLANKS = " \t\r\v\f"


def _lock_line(raw: str) -> str:
    """The first non-empty line, stripped at its ends only, as both wrappers read it.

    A leading UTF-8 byte-order mark is dropped, as PowerShell's ``Get-Content`` drops it.
    """
    raw = raw[1:] if raw.startswith("\ufeff") else raw
    for line in raw.split("\n"):
        line = line.strip(_LOCK_BLANKS)
        if line:
            return line
    return ""


def read_lock(project_dir=".") -> Optional[Pin]:
    """The pin in ``.composer-image``, or ``None``. Never raises.

    The first non-empty line, stripped at its ends, must be a pinned reference
    whole; nothing inside it is removed. A malformed lock reads as no lock. The
    wrappers apply the same rule, so they never disagree about which image runs.
    """
    try:
        raw = lock_file(project_dir).read_text(encoding="utf-8")
    except (OSError, ValueError):
        return None
    match = PINNED_REF.match(_lock_line(raw))
    return Pin(version=match.group("tag")[1:], digest=match.group("digest")) if match else None


def lock_state(project_dir=".") -> "tuple[str, Optional[Pin]]":
    """``("absent" | "unreadable" | "valid", pin)``: a lock present but unusable is not "no lock"."""
    path = lock_file(project_dir)
    if not path.exists():
        return "absent", None
    pin = read_lock(project_dir)
    return ("valid", pin) if pin is not None else ("unreadable", None)


def write_lock(pin: Pin, project_dir=".") -> Path:
    path = lock_file(project_dir)
    rewrite_stack_file(path, pin.ref + "\n", root=project_dir, newline="\n")
    return path
