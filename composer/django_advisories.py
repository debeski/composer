"""Does the project image carry a Django with known security holes?

Django changes only with the project image: an inline DjangoLux update never
touches it. An image that is never rebuilt therefore keeps every hole published
since. The list is built into Composer, so the check makes no outbound call and
knows what was published up to ``AS_OF``; each Composer release refreshes it from
https://docs.djangoproject.com/en/dev/releases/security/ (docs/RELEASING.md).
"""

from __future__ import annotations

import re
from typing import Optional, Tuple

AS_OF = "2026-12-21"
#: ``{supported series: the first patch release with every fix published up to AS_OF}``.
FIXED_IN = {(5, 2): 20, (6, 0): 11, (6, 1): 4}

#: Prints nothing but the version; an image without Django prints an empty line.
VERSION_SCRIPT = "\n".join((
    "try:",
    "    import django",
    "    print(django.get_version())",
    "except ImportError:",
    "    print()",
))

CURRENT, BEHIND, ENDED = "current", "behind", "ended"


def parse(version: str) -> Optional[Tuple[int, int, Optional[int]]]:
    """``(major, minor, patch)``; patch is None for a prerelease. None when it is not a version."""
    match = re.fullmatch(r"(\d+)\.(\d+)(?:\.(\d+))?((?:a|b|rc|\.dev)\S*)?", (version or "").strip())
    if not match:
        return None
    return int(match.group(1)), int(match.group(2)), None if match.group(4) else int(match.group(3) or 0)


def assess(version: str) -> Optional[Tuple[str, str]]:
    """``(state, the release to move to)``, or None when the version cannot be judged.

    A series newer than the list is ``current``: this Composer knows nothing against it.
    """
    parsed = parse(version)
    if parsed is None:
        return None
    series, patch = parsed[:2], parsed[2]
    if series in FIXED_IN:
        fixed = FIXED_IN[series]
        state = CURRENT if patch is not None and patch >= fixed else BEHIND
        return state, f"{series[0]}.{series[1]}.{fixed}"
    if series > max(FIXED_IN):
        return CURRENT, ""
    oldest = min(FIXED_IN)
    return ENDED, f"{oldest[0]}.{oldest[1]}.{FIXED_IN[oldest]}"
