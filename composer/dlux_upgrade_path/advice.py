"""The sentences that tell an operator what to run, for a refused update and for the stored-files fix."""

from __future__ import annotations

from typing import Optional, Tuple

from ..versions import try_parse
from .schema_steps import _text, _triple, image_floor, IMAGE_GATED_STEPS, reachable_schema, SCHEMA_STEP_FLOORS


def _at_least(floor: Optional[Tuple[int, int, int]], held: str) -> str:
    """The higher of a schema step's DjangoLux ``floor`` and the image floor ``held``, as text."""
    if held and try_parse(held) is not None and (floor is None or try_parse(held) > try_parse(_text(floor))):
        return held
    return _text(floor) if floor else ""


def _held_note(held: str, baked: str) -> str:
    return (
        f"this project image bakes DjangoLux {baked or 'an older release'}, and the releases that would "
        f"follow need an image on {held} or later, so an inline update cannot get there"
    )


def _unverified_note(floor: str) -> str:
    return (
        f"; it needs a project image on DjangoLux {floor} or later, which Composer could not check: it "
        "could not read which DjangoLux this image bakes" if floor else ""
    )


def _image_step(reach: int, needed: int, refused: str, held: str = "") -> str:
    floor = _at_least(image_floor(reach, needed), held)
    where = f"DjangoLux {floor} or later" if floor else "a newer DjangoLux"
    image = (
        f"put the project image on {where} ('./start.sh pull' for a published image, or bump the "
        "django-lux pin and rebuild)"
    )
    comes = f"DjangoLux {refused} then comes with the image or installs with './start.sh dlux update'."
    steps = [schema for schema in SCHEMA_STEP_FLOORS if reach < schema <= needed]
    if all(schema in IMAGE_GATED_STEPS for schema in steps):
        return f"{image}, run './start.sh check --fix' (stack schema {needed}), then deploy; {comes}"
    return f"{image}, deploy it, then run './start.sh check --fix' (stack schema {needed}); {comes}"


def update_way_out(*, refused: str, needed: int, stamp: Optional[int], running, stone: Optional[str],
                   index_error: str = "", held: str = "", baked: str = "", unverified: str = "",
                   by_hand: str = "") -> str:
    """What to run when DjangoLux ``refused`` needs stack schema ``needed`` and the stack is on ``stamp``.

    ``held``: the lowest image floor that kept every release from being a stone
    (the image bakes ``baked``); ``unverified``: the stone's image floor when
    the baked DjangoLux could not be read. ``by_hand``: what ``check --fix``
    cannot change and schema 4 needs (``media_migration.by_hand_reason``).
    """
    if by_hand and (stamp or 0) < 4 <= needed:
        floor, reached = SCHEMA_STEP_FLOORS[4], _triple(running)
        if reached is not None and reached >= floor:
            first = ""
        elif stone and _triple(stone) >= floor:
            first = f"Run './start.sh dlux update --version {stone}' first{_unverified_note(unverified)}. "
        else:
            first = f"Put the project image on DjangoLux {_at_least(floor, held)} or later first. "
        return (
            f"{first}'check --fix' cannot bring this stack to schema 4 by itself: {by_hand}. After that, run "
            "'./start.sh check --fix', then './start.sh dlux update' again."
        )
    now = reachable_schema(stamp, running)
    if now >= needed:
        return (
            f"Run './start.sh check --fix' first (it brings this stack to schema {needed}), then "
            "'./start.sh dlux update' again."
        )
    if stone:
        after = reachable_schema(stamp, stone)
        first = (
            f"Run './start.sh dlux update --version {stone}' (the newest release this stack takes inline"
            f"{_unverified_note(unverified)}), then './start.sh check --fix'" + (f" (stack schema {after})" if after > (stamp or 0) else "")
        )
        if after >= needed:
            return first + ", then './start.sh dlux update' again."
        return first + ". After that, " + _image_step(after, needed, refused)
    lead = "No release newer than the running one installs inline on this stack" if not index_error else (
        f"Composer could not read the release index ({index_error}) to name a release this stack takes inline"
    )
    if held and not index_error:
        lead += f" ({_held_note(held, baked)})"
    return f"{lead}: " + _image_step(now, needed, refused, held)


def media_way_out(*, running, stamp: Optional[int], stone: Optional[str], index_error: str = "",
                  held: str = "", baked: str = "", unverified: str = "") -> str:
    """How to get DjangoLux to the stored-files floor (1.15.3) on this stack (``held`` and the rest as
    for ``update_way_out``)."""
    floor = SCHEMA_STEP_FLOORS[4]
    finish = "then run './start.sh check --fix' to make stored files private (stack schema 4)."
    stone_triple = _triple(stone) if stone else None
    if stone_triple is not None and stone_triple >= floor:
        return (
            f"Run './start.sh dlux update --version {stone}' (the newest release this stack takes inline; "
            f"stored files need DjangoLux {_text(floor)} or later{_unverified_note(unverified)}), {finish}"
        )
    if index_error:
        return (
            f"Update DjangoLux to {_text(floor)} or later: inline with './start.sh dlux update --version X', X "
            f"being the newest release this stack takes (Composer could not read the release index: "
            f"{index_error}), or with a project image built on it; {finish}"
        )
    why = f" ({_held_note(held, baked)})" if held else ""
    return (
        f"No release this stack takes inline reaches DjangoLux {_text(floor)}{why}: put the project image on "
        f"{_at_least(floor, held)} or later ('./start.sh pull' for a published image, or bump the django-lux "
        f"pin and rebuild), deploy, {finish}"
    )
