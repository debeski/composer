"""Which DjangoLux wheels are published: the simple index, topped up from per-release pages while PyPI's CDN lags."""

from __future__ import annotations

import json
import re
import time
import urllib.error
import urllib.request
from typing import Optional
from urllib.parse import quote

from .. import dlux_channel
from ..versions import try_parse
from .pypi_reads import _read_bounded, _retrying, _validated_https_url, ReleaseCandidate, ReleaseSourceError, Say

# Mirrored from dlux/updater/manifest.py — keep in step.
PYPI_SIMPLE_URL = "https://pypi.org/simple/django-lux/"
# One release's JSON. PyPI's CDN caches it apart from the project index, so it
# is fresh the moment a release is published while the index can lag for
# minutes (seen 2026-10-09 and 2026-11-25).
PYPI_RELEASE_URL = "https://pypi.org/pypi/django-lux/{version}/json"
MAX_INDEX_BYTES = 4 * 1024 * 1024
PROBE_TIMEOUT = 10

_LINK_RE = re.compile(r'(<a\s[^>]*href="([^"]+)"[^>]*>)([^<]+)</a>', re.IGNORECASE)
_YANKED_RE = re.compile(r"\sdata-yanked(?=[\s=>])", re.IGNORECASE)
_WHEEL_RE = re.compile(r"^django_lux-([0-9][^-]*)-py3-none-any\.whl$", re.IGNORECASE)


def fetch_index(*, opener=urllib.request.urlopen, sleep=time.sleep, attempts=None, say: Say = None) -> list:
    """Every published wheel, newest last. Digest comes from the index fragment.

    A yanked wheel is listed and marked: a pin may still name it.
    A read that fails is tried again after `RETRY_DELAYS`, as the download is.
    """
    request = urllib.request.Request(
        PYPI_SIMPLE_URL, headers={"User-Agent": "composer-dlux-updater/1"}
    )

    def read():
        with opener(request, timeout=30) as response:
            _validated_https_url(response.geturl())
            return _read_bounded(response, MAX_INDEX_BYTES).decode("utf-8", "replace")

    payload = _retrying(read, "Could not read the DjangoLux release index", sleep=sleep, attempts=attempts, say=say)

    candidates = []
    for tag, href, text in _LINK_RE.findall(payload):
        filename = text.strip()
        match = _WHEEL_RE.match(filename)
        if not match:
            continue
        version = match.group(1)
        if try_parse(version) is None:
            continue
        url, _, fragment = href.partition("#")
        digest = ""
        if fragment.startswith("sha256="):
            digest = fragment[len("sha256="):].strip().lower()
        if not re.fullmatch(r"[0-9a-f]{64}", digest):
            # No digest means nothing to verify the download against.
            continue
        try:
            url = _validated_https_url(url)
        except ReleaseSourceError:
            continue
        candidates.append(ReleaseCandidate(
            version=version, filename=filename, url=url, sha256=digest, yanked=bool(_YANKED_RE.search(tag)),
        ))
    return candidates


def fetch_release(version, *, opener=urllib.request.urlopen) -> Optional[ReleaseCandidate]:
    """The wheel of one exact release from its own JSON page, or None if unpublished.

    The same trust as the index: an approved HTTPS host, a SHA-256 digest to
    verify the download against, and (later) the attestation. A yanked or
    malformed release is treated as absent.
    """
    parsed = try_parse(version)
    if parsed is None:
        return None
    url = PYPI_RELEASE_URL.format(version=quote(str(version), safe=""))
    request = urllib.request.Request(url, headers={"User-Agent": "composer-dlux-updater/1"})
    try:
        with opener(request, timeout=PROBE_TIMEOUT) as response:
            _validated_https_url(response.geturl())
            payload = json.loads(_read_bounded(response, MAX_INDEX_BYTES).decode("utf-8"))
    except urllib.error.HTTPError as exc:
        if exc.code == 404:
            return None
        raise ReleaseSourceError(f"Could not read the DjangoLux {version} release page.") from exc
    except ReleaseSourceError:
        raise
    except Exception as exc:
        raise ReleaseSourceError(f"Could not read the DjangoLux {version} release page.") from exc
    if not isinstance(payload, dict) or not isinstance(payload.get("urls"), list):
        return None
    for entry in payload["urls"]:
        if not isinstance(entry, dict) or entry.get("yanked"):
            continue
        filename = str(entry.get("filename") or "")
        match = _WHEEL_RE.match(filename)
        if not match or try_parse(match.group(1)) != parsed:
            continue
        digest = str((entry.get("digests") or {}).get("sha256") or "").lower()
        if not re.fullmatch(r"[0-9a-f]{64}", digest):
            continue
        try:
            wheel_url = _validated_https_url(entry.get("url"))
        except ReleaseSourceError:
            continue
        return ReleaseCandidate(version=match.group(1), filename=filename, url=wheel_url, sha256=digest)
    return None


def likely_successors(candidates, *, prereleases=False) -> list:
    """Versions that may have been published since this (possibly stale) index.

    The next patch, minor and major after the newest release and the final of a
    newest prerelease; with ``prereleases``, also the next beta of each. A
    short, fixed list: each is one cheap request that is either fresh or a 404.
    """
    parsed = [v for v in (try_parse(c.version) for c in candidates) if v is not None]
    if not parsed:
        return []
    newest = max(parsed)
    major, minor, patch = (tuple(newest.release) + (0, 0, 0))[:3]
    finals = [f"{major}.{minor}.{patch + 1}", f"{major}.{minor + 1}.0", f"{major + 1}.0.0"]
    found = []
    if newest.pre:
        found.append(f"{major}.{minor}.{patch}")
        if prereleases:
            phase, number = newest.pre
            found.append(f"{major}.{minor}.{patch}{phase}{number + 1}")
    found += finals
    if prereleases:
        found += [f"{final}b1" for final in finals[:2]]
    known = set(parsed)
    return [v for v in dict.fromkeys(found) if try_parse(v) not in known]


def _merge(candidates, extra) -> list:
    known = {try_parse(c.version) for c in candidates}
    return list(candidates) + [c for c in extra if c is not None and try_parse(c.version) not in known]


def _probe(versions, opener) -> list:
    """Best effort: a probe that fails is simply not evidence of a release."""
    found = []
    for version in versions:
        try:
            found.append(fetch_release(version, opener=opener))
        except ReleaseSourceError:
            continue
    return [c for c in found if c is not None]


def published_candidates(*, opener=urllib.request.urlopen, target_version="", expected="",
                         channel=dlux_channel.STABLE, sleep=time.sleep, say: Say = None) -> list:
    """The index, topped up from per-release pages the CDN cannot have cached stale.

    A pin reads its own release page when the index lacks it; an unpinned read
    probes the likely successors of the newest release and the ``expected``
    release a recent check saw. Adding a candidate is not choosing it: channel
    and quarantine filtering still happen in `select_candidate`.
    """
    candidates = fetch_index(opener=opener, sleep=sleep, say=say)
    versions = {try_parse(c.version) for c in candidates}
    if target_version:
        if try_parse(target_version) in versions:
            return candidates
        return _merge(candidates, _probe([target_version], opener))
    probes = likely_successors(candidates, prereleases=dlux_channel.prereleases_allowed(channel))
    if expected and try_parse(expected) is not None and try_parse(expected) not in versions:
        probes = [expected] + [v for v in probes if try_parse(v) != try_parse(expected)]
    return _merge(candidates, _probe(probes, opener))
