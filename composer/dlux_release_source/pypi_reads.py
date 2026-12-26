"""Bounded, retried HTTPS reads from the hosts PyPI serves from, and the error and candidate types everything else here uses."""

from __future__ import annotations

import contextlib
import time
from dataclasses import asdict, dataclass
from typing import Callable, Optional
from urllib.parse import urlparse

from ..agent_protocol import redact_text

ALLOWED_DOWNLOAD_HOSTS = frozenset({"pypi.org", "files.pythonhosted.org"})


class ReleaseSourceError(RuntimeError):
    """The release could not be fetched or could not be trusted."""


@dataclass(frozen=True)
class ReleaseCandidate:
    version: str
    filename: str
    url: str
    sha256: str
    yanked: bool = False

    def as_dict(self) -> dict:
        return asdict(self)


def _validated_https_url(url: str) -> str:
    parsed = urlparse(str(url or ""))
    if parsed.scheme != "https" or parsed.hostname not in ALLOWED_DOWNLOAD_HOSTS:
        raise ReleaseSourceError("The update source returned an unapproved download URL.")
    if parsed.username or parsed.password or parsed.port not in (None, 443):
        raise ReleaseSourceError("The update source returned an unsafe download URL.")
    return parsed.geturl()


def _read_bounded(response, limit: int) -> bytes:
    declared = response.headers.get("Content-Length")
    if declared:
        try:
            if int(declared) > limit:
                raise ReleaseSourceError("The update source returned an oversized response.")
        except ValueError:
            pass
    payload = response.read(limit + 1)
    if len(payload) > limit:
        raise ReleaseSourceError("The update source returned an oversized response.")
    return payload


#: Waits before the second and third try of a network step that failed (a slow or
#: stalling link to PyPI drops for seconds at a time; seen on the 1.17.3 stable-channel check).
RETRY_DELAYS = (10, 30)
#: How a refusal after the last try ends.
GAVE_UP = "; nothing was installed. Try again."
#: Told, in one line, why nothing happens for a while.
Say = Optional[Callable[[str], None]]


def pause(delay, why, *, sleep=time.sleep, say: Say = None) -> None:
    """Wait before the next look at PyPI, and say so first. A console that is gone ends nothing."""
    if say is not None:
        with contextlib.suppress(OSError, ValueError):
            say(f"{why}. Trying again in {delay} seconds")
    sleep(delay)


def _retrying(read, failure, *, sleep=time.sleep, attempts=None, say: Say = None):
    """``read()``, tried again after each of `RETRY_DELAYS` when the network fails.

    A `ReleaseSourceError` (a refused redirect, an oversized answer) is final.
    """
    attempts = len(RETRY_DELAYS) + 1 if attempts is None else max(1, attempts)
    for attempt in range(attempts):
        if attempt:
            pause(RETRY_DELAYS[min(attempt, len(RETRY_DELAYS)) - 1], f"{failure} ({_reason(last)})", sleep=sleep, say=say)
        try:
            return read()
        except ReleaseSourceError:
            raise
        except Exception as exc:
            last = exc
    raise ReleaseSourceError(f"{failure} ({_reason(last)}){GAVE_UP}") from last


def _reason(exc) -> str:
    return redact_text(f"{type(exc).__name__}: {exc}")[:200]
