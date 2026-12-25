"""The way forward when a stack's schema and its DjangoLux hold each other back.

`check --fix` raises the stack schema one step at a time, and each step needs a
DjangoLux that can run the new layout; an inline update needs a stack schema at
least its release's ``requires.stack_schema``. On an old stack the two refusals
point at each other: the stored-files fix asks for a newer DjangoLux, and the
newest DjangoLux asks for `check --fix` first (break-it finding #1, 2026-11-25).

The way out is a stepping stone: the newest release this stack still takes
inline, then `check --fix`, and for what no inline release can reach, a project
image on a newer DjangoLux. "Takes inline" includes the release's image floor
(``requires.baked_image``): a release the project image is too old to run is no
stepping stone, however well it suits the stack schema. ``stepping_stone`` finds
that release from the release data itself: the PyPI index, and the release
manifest inside each wheel it probes. Nothing is hard-coded but the DjangoLux each schema step needs, which
the steps themselves define.

Probes read only the manifest: each wheel is checked against the index's SHA-256
but not its attestation, because nothing probed is installed (the update that
follows verifies its wheel in full). Probes are few: release floors only rise,
so a binary search finds the newest release the stack's schema allows.
"""

from .advice import media_way_out, update_way_out
from .schema_steps import parse_refusal
from .stone_search import find_stone, SPARE_PROBES, Stone

__all__ = [
    "find_stone", "media_way_out", "parse_refusal", "SPARE_PROBES", "Stone", "update_way_out",
]
