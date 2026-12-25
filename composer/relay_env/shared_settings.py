"""The SMTP_RELAY_* lines: which are shared, which are missing or the project's own, and the Compose text with them moved into the shared block."""

from __future__ import annotations

import re
from typing import Any, Dict, List, Optional

from ..stack_cleanup import StackCleanupError
from .compose_blocks import _anchor_block, _relay_block

PASSWORD = "SMTP_RELAY_PASSWORD"
PASSWORD_SET = "SMTP_RELAY_PASSWORD_SET"
PASSWORD_SET_VALUE = "${SMTP_RELAY_PASSWORD:+yes}"
LEGACY_KEYS = ("SMTP_RELAY_HOST", "SMTP_RELAY_PORT", "SMTP_RELAY_USE_TLS", "SMTP_RELAY_USER")
MAIL_KEYS = ("SMTP_RELAY_HOST", "SMTP_RELAY_PORT", "SMTP_RELAY_USE_TLS", "SMTP_RELAY_USE_SSL", "SMTP_RELAY_USER")
TLS_KEYS = ("SMTP_RELAY_TLS_VERIFY", "SMTP_RELAY_CA_FILE")
SHARED_KEYS = MAIL_KEYS + TLS_KEYS
MAIL_MANAGED = MAIL_KEYS + (PASSWORD_SET,)
MANAGED_KEYS = SHARED_KEYS + (PASSWORD_SET,)
COMMENT = (
    "# The relay's provider settings. Shared so the Email step can show what the",
    "# relay uses; the password itself reaches smtp-relay only, web gets set/unset.",
    "# SMTP_RELAY_USE_SSL empty: SSL on port 465, STARTTLS (SMTP_RELAY_USE_TLS) otherwise.",
)
TLS_COMMENT = (
    "# The relay signs in only to a provider whose certificate a trusted CA issued for",
    "# its host. SMTP_RELAY_CA_FILE adds a private CA (a bundle mounted into smtp-relay);",
    "# SMTP_RELAY_TLS_VERIFY=False switches the check off.",
)
DEFAULTS = {
    "SMTP_RELAY_USE_SSL": "${SMTP_RELAY_USE_SSL:-}",
    "SMTP_RELAY_TLS_VERIFY": "${SMTP_RELAY_TLS_VERIFY:-True}",
    "SMTP_RELAY_CA_FILE": "${SMTP_RELAY_CA_FILE:-}",
}
MAIL, TLS = "mail", "tls"

CURRENT, LEGACY, CUSTOM, NO_SERVICE = "current", "legacy", "custom", "no-service"
# The first DjangoLux whose relay checks the provider's certificate, and whose Email step says so.
CERTIFICATE_CHECK = (1, 16, 2)
_PASSWORD_REFERENCE = re.compile(r"^\$\{SMTP_RELAY_PASSWORD(?::?-)?\}$")


class RelayEnvError(StackCleanupError):
    """The stack is not in a shape this rewrite recognizes."""


def _pass_through(key: str, value: Optional[str]) -> bool:
    """``${KEY:-default}`` (or ``${KEY-default}``): the variable, else a default written into the file."""
    if value is None:
        return False
    return bool(re.fullmatch(rf"\$\{{{re.escape(key)}(?::?-)[^}}\"'\\$\n]*\}}", value))


def _part(keys, managed, shared, own, details) -> bool:
    """Whether one group of shared lines is still to add; what stops it goes to ``details``."""
    if any(key in shared for key in managed):
        differ = [key for key in keys if key in shared and not _pass_through(key, shared[key][1])]
        if PASSWORD_SET in managed and PASSWORD_SET in shared and shared[PASSWORD_SET][1] != PASSWORD_SET_VALUE:
            differ.append(PASSWORD_SET)
        lacking = [key for key in managed if key not in shared]
        if differ:
            details.append("x-environment sets " + ", ".join(differ) + " differently from the generated lines")
        if lacking:
            details.append("x-environment lacks " + ", ".join(lacking))
        return False
    literal = [key for key in keys if key in own and not _pass_through(key, own[key][1])]
    if PASSWORD_SET in managed and PASSWORD_SET in own:
        literal.append(PASSWORD_SET)
    if literal:
        details.append("smtp-relay sets " + ", ".join(literal) + " to its own value")
    if keys == MAIL_KEYS:
        missing = [key for key in LEGACY_KEYS if key not in own]
        if missing:
            details.append("smtp-relay is not passed " + ", ".join(missing))
    return True


def classify(contents: str) -> Dict[str, Any]:
    """``{"state", "pending", "details", "shared_password"}`` for one compose file's text."""
    contents = contents.replace("\r\n", "\n")
    lines = contents.splitlines(keepends=True)
    relay = _relay_block(lines, contents)
    if relay is None:
        return {"state": NO_SERVICE, "pending": [], "details": [], "shared_password": False}
    block = _anchor_block(lines)
    shared = block["entries"] if block else {}
    shared_password = PASSWORD in shared
    details: List[str] = []
    if shared_password:
        details.append("x-environment passes SMTP_RELAY_PASSWORD to every service that merges it")
    if block is None:
        details.append("Composer cannot read an anchored x-environment block")
    elif relay["problem"]:
        details.append(relay["problem"])
    elif block["anchor"] not in relay["merges"]:
        details.append(f"smtp-relay's environment does not merge *{block['anchor']}")
    if details:
        return {"state": CUSTOM, "pending": [], "details": details, "shared_password": shared_password}

    own = relay["entries"]
    password = own.get(PASSWORD)
    if password is None:
        details.append("smtp-relay is not passed SMTP_RELAY_PASSWORD")
    elif not _PASSWORD_REFERENCE.match(password[1] or ""):
        details.append('smtp-relay\'s SMTP_RELAY_PASSWORD is not "${SMTP_RELAY_PASSWORD:-}"')
    pending = [
        name for name, keys, managed in ((MAIL, MAIL_KEYS, MAIL_MANAGED), (TLS, TLS_KEYS, TLS_KEYS))
        if _part(keys, managed, shared, own, details)
    ]
    overrides = [key for key in MANAGED_KEYS if key in own and key in shared and own[key][1] != shared[key][1]]
    if overrides:
        details.append("smtp-relay sets its own " + ", ".join(overrides))
    if details:
        return {"state": CUSTOM, "pending": [], "details": details, "shared_password": False}
    return {"state": LEGACY if pending else CURRENT, "pending": pending, "details": [], "shared_password": False}


def migrate_compose(contents: str) -> str:
    """The compose text with the relay's settings in the shared block and out of ``smtp-relay``."""
    state = classify(contents)
    if state["state"] == CURRENT:
        return contents
    if state["state"] != LEGACY:
        raise RelayEnvError(
            "The SMTP relay's settings are not in the generated form ("
            + ("; ".join(state["details"]) or state["state"]) + ")."
        )
    crlf = "\r\n" in contents
    contents = contents.replace("\r\n", "\n")
    lines = contents.splitlines(keepends=True)
    block = _anchor_block(lines)
    own = _relay_block(lines, contents)["entries"]
    indent = block["indent"]
    moved = (MAIL_KEYS if MAIL in state["pending"] else ()) + (TLS_KEYS if TLS in state["pending"] else ())
    values = {key: (own[key][1] if key in own else DEFAULTS[key]) for key in moved}
    added: List[str] = []
    if MAIL in state["pending"]:
        insert = block["insert"]
        added += [f"{indent}{line}\n" for line in COMMENT]
        added += [f'{indent}{key}: "{values[key]}"\n' for key in MAIL_KEYS]
        added.append(f'{indent}{PASSWORD_SET}: "{PASSWORD_SET_VALUE}"\n')
    else:
        insert = block["entries"][PASSWORD_SET][0] + 1
    if TLS in state["pending"]:
        added += [f"{indent}{line}\n" for line in TLS_COMMENT]
        added += [f'{indent}{key}: "{values[key]}"\n' for key in TLS_KEYS]
    removed = sorted((own[key][0] for key in moved if key in own), reverse=True)
    for position in removed:
        del lines[position]
    insert -= sum(1 for position in removed if position < insert)
    if insert > 0 and not lines[insert - 1].endswith("\n"):
        lines[insert - 1] += "\n"
    lines[insert:insert] = added
    text = "".join(lines)
    return text.replace("\n", "\r\n") if crlf else text
