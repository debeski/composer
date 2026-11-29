"""The deployment update policy the resident pair enforces.

``DLUX_UPDATE_POLICY`` reaches composer-agent and composer-executor through their
Compose ``environment`` (from ``.secrets/.env``), which ``web`` cannot change. So
the pair refuses what the policy refuses even when a compromised ``web`` writes the
image trigger or an operation request straight onto the runtime volume.

- ``all``: every update path (the default);
- ``none``: no updates;
- a comma list of the paths it allows: ``inline`` (DjangoLux inline runtime
  updates), ``image`` (application image updates), ``composer`` (resident
  Composer updates). ``inline`` alone is the 1.11.0 value; ``image`` and
  ``image,composer`` are the image-only policies.

Checks and rollbacks stay allowed, and so does the operator's own shell
(``./start.sh update``, ``agent update``): only the requests the resident pair
answers are refused. An unknown value, an empty item or a keyword inside a list
counts as ``none``.

Readers older than the list form (DjangoLux before ``PATH_LIST_DJANGOLUX``,
Composer before ``PATH_LIST_COMPOSER``) know only ``all``, ``inline`` and
``none``, so they read any other list as ``none``: the policy fails closed
across versions. DjangoLux mirrors this module in ``dlux/updater/policy.py``;
``tests/fixtures/update_policy_cases.json`` is the contract both test.
"""

import os
from typing import FrozenSet, Iterable, Mapping, Optional, Tuple

ENV_KEY = "DLUX_UPDATE_POLICY"
ALL = "all"
INLINE = "inline"
NONE = "none"
#: The values every reader understands (DjangoLux 1.17.0, Composer 1.11.0).
POLICIES = (ALL, INLINE, NONE)

INLINE_UPDATE = "inline"
IMAGE_UPDATE = "image"
COMPOSER_UPDATE = "composer"
#: Every update path, in the order a canonical list names them.
PATHS = (INLINE_UPDATE, IMAGE_UPDATE, COMPOSER_UPDATE)
IMAGE_ONLY = IMAGE_UPDATE
IMAGE_AND_COMPOSER = f"{IMAGE_UPDATE},{COMPOSER_UPDATE}"

#: The first DjangoLux that reads a list (``image``, ``image,composer``); older
#: ones read it as ``none``. ``check --fix`` offers the lists only from here on.
PATH_LIST_DJANGOLUX = (1, 17, 1)
#: The first Composer whose resident pair reads a list.
PATH_LIST_COMPOSER = "1.12.0b2"

_WHAT = {
    INLINE_UPDATE: "inline DjangoLux updates",
    IMAGE_UPDATE: "application image updates",
    COMPOSER_UPDATE: "Composer updates",
}

#: Exit code of a refused request, as for any other refusal the pair answers.
REFUSED_EXIT = 2


def parse(value) -> Tuple[FrozenSet[str], bool]:
    """``(allowed paths, valid)``: empty means ``all``; anything unknown allows nothing."""
    text = str(value if value is not None else "").strip().lower()
    if not text or text == ALL:
        return frozenset(PATHS), True
    if text == NONE:
        return frozenset(), True
    items = [item.strip() for item in text.split(",")]
    if not all(item in PATHS for item in items):
        return frozenset(), False
    return frozenset(items), True


def canonical(paths: Iterable[str]) -> str:
    """The value naming ``paths``: ``all``, ``none``, or the list in ``PATHS`` order."""
    allowed = set(paths)
    if allowed >= set(PATHS):
        return ALL
    return ",".join(path for path in PATHS if path in allowed) or NONE


def normalize(value) -> Tuple[str, bool]:
    """``(policy, valid)``: the canonical value; empty means ``all``, unknown ``none``."""
    paths, valid = parse(value)
    return canonical(paths), valid


def needs_path_lists(value) -> bool:
    """Does a reader without path lists (DjangoLux 1.17.0, Composer 1.11.x) read this valid value
    as ``none``? It compares the value as written: ``inline,image,composer`` means ``all`` here
    and ``none`` there."""
    text = str(value if value is not None else "").strip().lower()
    return parse(value)[1] and text not in ("",) + POLICIES


def intersect(first, second) -> str:
    """The paths both values allow: DjangoLux's rule when its value and the pair's differ."""
    return canonical(parse(first)[0] & parse(second)[0])


def describe(policy: str) -> str:
    """What ``policy`` allows, for a check line."""
    allowed = parse(policy)[0]
    if allowed >= set(PATHS):
        return "every update path is allowed"
    if not allowed:
        return "updates are refused unless run from this shell; checks and rollbacks still run"
    named = " and ".join(_WHAT[path] for path in PATHS if path in allowed)
    refused = " and ".join(_WHAT[path] for path in PATHS if path not in allowed)
    return f"{named} only; {refused} are refused unless run from this shell"


def current(env: Optional[Mapping[str, str]] = None) -> str:
    return normalize((os.environ if env is None else env).get(ENV_KEY, ""))[0]


def allows(kind: str, env: Optional[Mapping[str, str]] = None) -> bool:
    return kind in parse(current(env))[0]


def refusal(kind: str, env: Optional[Mapping[str, str]] = None) -> str:
    return (
        f"Refused by the deployment update policy ({ENV_KEY}={current(env)}): "
        f"{_WHAT[kind]} are deployed from the server, not requested from the application."
    )
