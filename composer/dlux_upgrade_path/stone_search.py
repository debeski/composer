"""Finds the stepping stone from the release data itself, with few probes of release manifests."""

from __future__ import annotations

import shutil
import tempfile
import urllib.request
from pathlib import Path
from typing import Dict, List, NamedTuple, Optional, Sequence

from .. import dlux_channel, dlux_release_source as release_source
from ..dlux_package_update import image_floor_problem, manifest_floor
from ..versions import try_parse

# Beyond the binary search's own probes: for walking down past releases that are not installed inline.
SPARE_PROBES = 4


class _Prober:
    """Reads release manifests, each at most once; ``memory`` carries them over to the next check."""

    def __init__(self, opener, limit: int, memory=None):
        self.opener = opener
        self.limit = limit
        self.cache: Dict[str, Optional[dict]] = {}
        self.memory = memory if memory is not None else release_source.WheelMemory()
        self.workdir = Path(tempfile.mkdtemp(prefix="composer-dlux-path-"))

    def __call__(self, candidate) -> Optional[dict]:
        if candidate.version in self.cache:
            return self.cache[candidate.version]
        if len(self.cache) >= self.limit:
            raise LookupError("probe limit")
        key = release_source.WheelMemory.key(candidate)
        try:
            raw = self.memory.probed.get(key)
            if raw is None:
                wheel = release_source.download_wheel(
                    candidate, self.workdir / candidate.filename, opener=self.opener, attempts=1
                )
                raw = release_source.read_wheel_manifest(wheel)
                wheel.unlink()
                self.memory.probed[key] = raw
            manifest = release_source.normalize_manifest(raw, candidate.version)
        except release_source.ReleaseSourceError:
            manifest = None
        self.cache[candidate.version] = manifest
        return manifest

    def close(self):
        shutil.rmtree(self.workdir, ignore_errors=True)


def _allows_stack(manifest: Optional[dict]) -> bool:
    return manifest is not None and not manifest.get("stack_schema_reason")


def _floor_text(floor: str) -> str:
    """A ``baked_image`` floor as a version to name: ``>=1.15.0b1`` reads ``1.15.0b1``."""
    return floor[2:].strip() if floor.startswith(">=") and "," not in floor else floor


def _lowest(floors: Sequence[str]) -> str:
    readable = [floor for floor in floors if try_parse(floor) is not None]
    return min(readable, key=try_parse) if readable else (floors[0] if floors else "")


def stepping_stone(
    running,
    *,
    below: str = "",
    channel: str = dlux_channel.STABLE,
    exclude: Sequence[str] = (),
    baked: str = "",
    report: Optional[dict] = None,
    opener=urllib.request.urlopen,
    limit: Optional[int] = None,
    memory=None,
) -> Optional[str]:
    """The newest release above ``running`` this stack takes inline, or None.

    "Takes inline" is the release manifest's own verdict for this stack (its
    stack schema floor against compose.yml's stamps, its migration policy, its
    Composer floor), as `dlux update` would judge it, and its image floor
    against ``baked``, the DjangoLux the project image bakes (unknown when
    empty: no release is held back for it). ``below`` bounds the search (the
    release that was refused); ``exclude`` drops quarantined releases. A yanked
    release is never named.
    ``report``, when given, receives ``held`` (the image floors that held
    releases back) and ``floor`` (the stone's own image floor). Raises
    ``release_source.ReleaseSourceError`` when the index cannot be read, or when
    ``limit`` releases (by default as many as the index needs) did not decide it.
    """
    report = {} if report is None else report
    report.setdefault("held", [])
    report.setdefault("floor", "")

    def image_allows(candidate, manifest) -> bool:
        floor = manifest_floor(manifest)
        if not image_floor_problem(candidate.version, floor, baked):
            return True
        report["held"].append(_floor_text(floor))
        return False

    current = try_parse(".".join(map(str, running)) if isinstance(running, tuple) else str(running or ""))
    ceiling = try_parse(below) if below else None
    skipped = {parsed for parsed in map(try_parse, exclude) if parsed is not None}
    prereleases = dlux_channel.prereleases_allowed(channel)
    pool = []
    # Advice inside `check`: one read, so a host without PyPI is not held 40 s.
    for candidate in release_source.fetch_index(opener=opener, attempts=1):
        parsed = try_parse(candidate.version)
        if parsed is None or parsed.is_devrelease or parsed in skipped or candidate.yanked:
            continue
        if parsed.is_prerelease and not prereleases:
            continue
        if current is not None and parsed <= current:
            continue
        if ceiling is not None and parsed >= ceiling:
            continue
        pool.append((parsed, candidate))
    pool.sort(key=lambda item: item[0])
    candidates = [candidate for _parsed, candidate in pool]
    if not candidates:
        return None
    probe = _Prober(opener, limit or len(candidates).bit_length() + SPARE_PROBES, memory)
    try:
        # Floors only rise with the version: find the newest release whose floor
        # this stack meets, then walk down past any the manifest refuses inline.
        low, high = 0, len(candidates) - 1
        newest_allowed = -1
        while low <= high:
            middle = (low + high) // 2
            manifest = probe(candidates[middle])
            # An unreadable manifest is no evidence either way: look below it.
            if _allows_stack(manifest) and image_allows(candidates[middle], manifest):
                newest_allowed = max(newest_allowed, middle)
                low = middle + 1
            else:
                high = middle - 1
        for index in range(newest_allowed, -1, -1):
            manifest = probe(candidates[index])
            if _allows_stack(manifest) and manifest.get("inline_safe") and image_allows(candidates[index], manifest):
                report["floor"] = _floor_text(manifest_floor(manifest))
                return candidates[index].version
        return None
    except LookupError as exc:
        raise release_source.ReleaseSourceError(f"{probe.limit} releases read without an answer") from exc
    finally:
        probe.close()


class Stone(NamedTuple):
    """What ``find_stone`` learnt; ``**stone._asdict()`` passes it to the advice functions."""

    stone: Optional[str]
    index_error: str = ""
    #: The lowest image floor that held releases back, when no stone remains.
    held: str = ""
    #: The DjangoLux the project image bakes, as read ("" when unknown).
    baked: str = ""
    #: The stone's own image floor, when ``baked`` is unknown and so unchecked.
    unverified: str = ""


def find_stone(running, *, below: str = "", channel: str = dlux_channel.STABLE,
               exclude: Sequence[str] = (), baked: str = "", memory=None) -> Stone:
    """The stepping stone and what the advice needs to name it, never raising."""
    baked = str(baked or "").strip()
    baked = baked if try_parse(baked) is not None else ""
    report: dict = {}
    try:
        stone = stepping_stone(running, below=below, channel=channel, exclude=exclude, baked=baked, report=report,
                              memory=memory)
    except release_source.ReleaseSourceError as exc:
        return Stone(None, str(exc), baked=baked)
    except Exception as exc:  # the advice must never take the refusal down with it
        return Stone(None, f"{type(exc).__name__}: {exc}", baked=baked)
    held: List[str] = report.get("held") or []
    return Stone(
        stone,
        held="" if stone else _lowest(held),
        baked=baked,
        unverified=report.get("floor", "") if stone and not baked else "",
    )
