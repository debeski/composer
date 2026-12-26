"""Choosing one release out of the published ones: a pin, or the newest the channel and the quarantine allow, re-reading while the index lags."""

from __future__ import annotations

import time
import urllib.error
import urllib.request

from .. import dlux_channel
from ..versions import try_parse
from .pypi_reads import pause, ReleaseCandidate, ReleaseSourceError, Say
from .release_index import published_candidates

# Seconds between re-reads while PyPI's CDN serves a stale view of a new release.
INDEX_RETRY_DELAYS = (3, 6, 12)


def resolve_candidate(target_version="", *, channel=dlux_channel.STABLE, exclude=(), expected="", installed="",
                      opener=urllib.request.urlopen, sleep=time.sleep, say: Say = None) -> ReleaseCandidate:
    """`select_candidate` over `published_candidates`, re-reading while it lags.

    A pin that is not published yet, or an unpinned resolve that lands below
    ``expected``, re-reads a few times before giving its answer. It never pins
    to ``expected``: the channel may have changed.
    """
    wanted = try_parse(expected) if expected and not target_version else None
    for delay in INDEX_RETRY_DELAYS + (None,):
        candidates = published_candidates(
            opener=opener, target_version=target_version, expected=expected if wanted else "",
            channel=channel, sleep=sleep, say=say,
        )
        try:
            candidate = select_candidate(candidates, target_version, channel=channel, exclude=exclude,
                                         installed=installed)
        except ReleaseSourceError:
            if not target_version or delay is None:
                raise
            pause(delay, f"PyPI does not list DjangoLux {target_version} yet", sleep=sleep, say=say)
            continue
        current = try_parse(candidate.version)
        if any(entry.yanked and try_parse(entry.version) == wanted for entry in candidates):
            return candidate  # the index has it, withdrawn: there is nothing to wait for
        if wanted is None or delay is None or current is None or current >= wanted:
            return candidate
        pause(delay, f"PyPI does not list DjangoLux {expected} yet, which the last check found", sleep=sleep, say=say)
    raise AssertionError("unreachable")


def select_candidate(candidates, target_version="", *, channel=dlux_channel.STABLE,
                     exclude=(), installed="") -> ReleaseCandidate:
    """Pin to ``target_version`` when given, otherwise the newest eligible release.

    ``channel`` decides only whether prereleases are eligible. On stable there is
    deliberately no "fall back to a prerelease when no stable exists": a
    deployment that never opted in must get "nothing available", not a beta.

    An explicit ``target_version`` is honoured on either channel. That is not a
    hole — pinning is how a rollback and a `--version` install work, both of
    which are already deliberate operator acts naming an exact release.

    ``exclude`` lists releases the newest-release choice skips: the ones this
    deployment quarantined after a failed update. A pin ignores it; the update
    decides whether a quarantined release may be retried.

    The newest-release choice skips a yanked release too, unless it is the
    ``installed`` one: a deployment that already runs it must not be moved to an
    older release.
    """
    if not candidates:
        raise ReleaseSourceError("No DjangoLux release is available to install.")
    if target_version:
        wanted = try_parse(target_version)
        for candidate in candidates:
            if candidate.version == target_version:
                return candidate
            parsed = try_parse(candidate.version)
            if wanted is not None and parsed is not None and parsed == wanted:
                return candidate
        raise ReleaseSourceError(f"DjangoLux {target_version} is not published.")

    allow_prereleases = dlux_channel.prereleases_allowed(channel)
    excluded = {parsed for parsed in map(try_parse, exclude) if parsed is not None}
    running = try_parse(installed)
    pool = []
    skipped = []
    for candidate in candidates:
        parsed = try_parse(candidate.version)
        if parsed is None or parsed.is_devrelease:
            continue
        if parsed.is_prerelease and not allow_prereleases:
            continue
        if candidate.yanked and parsed != running:
            continue
        if parsed in excluded:
            skipped.append(candidate.version)
            continue
        pool.append((parsed, candidate))
    if not pool:
        note = f" (skipped quarantined {', '.join(skipped)})" if skipped else ""
        raise ReleaseSourceError(
            "No DjangoLux release is available to install on the "
            f"{dlux_channel.normalize_channel(channel)} channel{note}."
        )
    return max(pool, key=lambda item: item[0])[1]
