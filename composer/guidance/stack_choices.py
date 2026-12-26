"""The questions about how the stack runs: which front proxies to trust, which updates the app may request, and whether Redis keeps its append-only file."""

from __future__ import annotations

from typing import Optional

from .prompting import _reader, ask, ask_text


def ask_front_proxy(*, reader=None, stream=None) -> Optional[str]:
    """The ``DLUX_FRONT_PROXY`` value for the operator's answer, or None when skipped."""
    from .. import front_proxy

    choice = ask(
        "How do users reach this server?",
        [
            ("1", "through a front proxy (a load balancer, pfSense, another nginx): give its address"),
            ("2", "directly, with no proxy in front: Caddy records the address that connects to it"),
            ("3", "keep trusting forwarded addresses from every private network (how it works now)"),
        ],
        "3",
        intro=[
            "Caddy takes the client address DjangoLux records (login lockout, audit log) from",
            "X-Forwarded-For. Trusting every private network lets a client on one choose its address.",
        ],
        reader=reader,
        stream=stream,
    )
    if choice == "1":
        def check(value: str) -> str:
            _entries, invalid = front_proxy.parse_ranges(value)
            if invalid:
                return f"Not an IP address or CIDR range: {', '.join(invalid)}. Separate entries with spaces."
            return ""

        return ask_text(
            "  Front proxy address(es), space-separated (10.0.0.5 or 10.0.0.0/24): ", check,
            reader=reader, stream=stream,
        )
    if choice == "2":
        return ""
    if choice == "3":
        return front_proxy.PRIVATE_RANGES
    return None


def ask_update_policy(current: str, *, path_lists: bool = False, reader=None, stream=None) -> Optional[str]:
    """The ``DLUX_UPDATE_POLICY`` value for the operator's answer (default: the policy in force), or None.

    ``path_lists`` adds the image-only policies, which only DjangoLux and a resident pair new enough
    to read them understand (``update_policy.PATH_LIST_DJANGOLUX`` / ``PATH_LIST_COMPOSER``).
    The value names answer too, a list in any order, case or spacing (``Composer, image``)."""
    from .. import update_policy

    raw_reader = _reader(reader)

    def named(prompt: str) -> str:
        answer = str(raw_reader(prompt)).strip()
        policy, valid = update_policy.normalize(answer)
        return policy if answer and valid else answer

    values = [(update_policy.ALL, "all: DjangoLux inline updates, application image and Composer updates")]
    if path_lists:
        values += [
            (update_policy.IMAGE_AND_COMPOSER,
             "image,composer: application image and Composer updates, no inline DjangoLux updates"),
            (update_policy.IMAGE_ONLY, "image: application image updates only"),
        ]
    values += [
        (update_policy.INLINE, "inline: DjangoLux inline updates only"),
        (update_policy.NONE, "none: no updates from the app; you update from this shell"),
    ]
    by_key = {str(number): value for number, (value, _label) in enumerate(values, 1)}
    options = [(key, label) for key, (_value, label) in zip(by_key, values)]
    default = next((key for key, value in by_key.items() if value == current), "1")
    choice = ask(
        "Which updates may the app request from its Updates card?",
        options,
        default,
        intro=["Checks, rollbacks and your own './start.sh update' stay allowed whatever you choose."],
        aliases={value: key for key, value in by_key.items()},
        reader=named,
        stream=stream,
    )
    return by_key.get(choice) if choice else None


def ask_redis(*, reader=None, stream=None) -> bool:
    """True to switch Redis to snapshots (the default), False to keep its append-only file."""
    choice = ask(
        "Redis keeps an append-only file, which a hard stop can leave half-written. Switch it to snapshots?",
        [
            ("y", "yes: RDB snapshots; up to a minute of cache and sessions is lost after a crash"),
            ("n", "no: keep the append-only file"),
        ],
        "y",
        skip=False,
        reader=reader,
        stream=stream,
    )
    return choice == "y"
