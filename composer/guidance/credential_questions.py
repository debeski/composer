"""Taking a secret from the operator: the first admin's password and DLUX_KEY, never echoed, and showing a new key once."""

from __future__ import annotations

import secrets
import sys
from typing import Callable, Optional, Tuple

from .prompting import ask
from .secret_lines import _UNSAFE_VALUE

ADMIN_KEY = "ADMIN_PASS"
ADMIN_DEFAULT = "admin"
ADMIN_WHY = (
    "It is used only to create the first admin account (user 'admin'); an admin that already exists is "
    "never changed."
)
ADMIN_MIN_LENGTH = 8


def admin_pass_unset(value: Optional[str]) -> bool:
    """True for an ``ADMIN_PASS`` with which DjangoLux's migrator creates no admin: empty or ``admin``."""
    text = str(value or "").strip()
    if len(text) >= 2 and text[0] == text[-1] and text[0] in "\"'":
        text = text[1:-1].strip()
    return not text or text == ADMIN_DEFAULT


def _hidden(prompt: str) -> str:
    import getpass

    return getpass.getpass(prompt)


def ask_admin_pass(*, reader: Callable[[str], str] = _hidden, stream=None) -> Optional[str]:
    """A new ``ADMIN_PASS``, typed twice without echo; None on Enter, end of input or three failed tries.

    The value is never printed: not in the question, an error or the summary.
    """
    out = stream or sys.stderr
    print("\n".join([
        "",
        "? The admin account has no password yet (ADMIN_PASS is empty or 'admin'), so none will be created.",
        f"  {ADMIN_WHY}",
        "  Type one (it is not shown), or press Enter to skip.",
    ]), file=out, flush=True)
    for _attempt in range(3):
        try:
            first = str(reader("  Admin password: "))
            if not first:
                return None
            problem = ""
            if len(first) < ADMIN_MIN_LENGTH:
                problem = f"Use at least {ADMIN_MIN_LENGTH} characters."
            elif first.strip() != first or first == ADMIN_DEFAULT:
                problem = "Use a password without leading or trailing spaces, other than 'admin'."
            elif _UNSAFE_VALUE.search(first):
                problem = "Use a password without quotes, '#', backslashes or line breaks (the secrets file keeps them)."
            if problem:
                print(f"  {problem}", file=out)
                continue
            second = str(reader("  The same again: "))
        except (EOFError, KeyboardInterrupt):
            print("", file=out)
            return None
        if second == first:
            return first
        print("  The two entries differ.", file=out)
    return None


DLUX_KEY = "DLUX_KEY"


def ask_dlux_key(
    *, reader=None, secret_reader: Callable[[str], str] = _hidden, stream=None,
) -> Tuple[Optional[str], bool]:
    """``(key, created)``: a new random ``DLUX_KEY``, or one the operator already has; ``(None, False)`` for a skip."""
    from ..dlux_key_env import MIN_LENGTH

    out = stream or sys.stderr
    choice = ask(
        "This stack has no DLUX_KEY yet. Create one?",
        [
            ("1", "create a new random key; it is shown once, so have a safe place ready for it"),
            ("2", "use a key I have: this stack's own, or that of the server whose backup I will restore here"),
        ],
        "1",
        intro=[
            "It locks the secrets DjangoLux stores (two-factor, mail, sign-in) and the server-key backups.",
            "Nothing is locked with it until you run './start.sh run -m web dlux_key relock'.",
        ],
        reader=reader,
        stream=stream,
    )
    if choice == "1":
        return secrets.token_urlsafe(38), True
    if choice != "2":
        return None, False
    for _attempt in range(3):
        try:
            value = str(secret_reader("  DLUX_KEY (not shown): ")).strip()
        except (EOFError, KeyboardInterrupt):
            print("", file=out)
            return None, False
        if not value:
            return None, False
        if len(value) < MIN_LENGTH:
            print(f"  A DLUX_KEY has at least {MIN_LENGTH} characters.", file=out)
        elif _UNSAFE_VALUE.search(value) or any(char.isspace() for char in value):
            print("  Use a key without spaces, quotes, '#' or backslashes (the secrets file keeps them).", file=out)
        else:
            return value, False
    return None, False


def show_new_dlux_key(value: str, stream=None) -> bool:
    """Show a key this run created, once, at a terminal only. Never part of a message, a report or a log."""
    out = stream or sys.stderr
    if not getattr(out, "isatty", lambda: False)():
        return False
    print("\n".join([
        "", "🔑 DLUX_KEY, shown once:", "", f"    {value}", "",
        "Save it somewhere safe, outside this server. Without it the stored secrets and the server-key",
        "backups cannot be opened, here or on another server.", "",
    ]), file=out, flush=True)
    return True
