"""Asking at a terminal: when a question may be asked, waiting for the answer with a time limit, and choosing from a list or typing a value."""

from __future__ import annotations

import os
import select
import sys
from typing import Callable, Mapping, Optional, Sequence, Tuple

from ..confirmation import assume_yes_from_env

SKIP = "s"
ASK_AGAIN = "./start.sh check --fix asks again"
#: How long a question waits for an answer before it counts as skipped.
QUESTION_TIMEOUT_ENV = "COMPOSER_QUESTION_TIMEOUT_SECONDS"
DEFAULT_QUESTION_TIMEOUT = 600.0
#: Words accepted for a one-letter answer.
_ALIASES = {"yes": "y", "no": "n", "skip": SKIP}


class QuestionTimeout(EOFError):
    """Nobody answered in time: the terminal may be gone while its client still runs (R2-017)."""


def question_timeout() -> float:
    raw = os.environ.get(QUESTION_TIMEOUT_ENV, "").strip()
    try:
        value = float(raw) if raw else DEFAULT_QUESTION_TIMEOUT
    except ValueError:
        value = DEFAULT_QUESTION_TIMEOUT
    return max(1.0, value)


def timed_input(prompt: str = "", *, stdin=None, timeout: Optional[float] = None) -> str:
    """``input()`` that gives up after ``question_timeout()`` seconds.

    A terminal that goes away while ``docker run -t`` keeps running never sends
    end of input, so a plain ``input()`` waited for good and held the operation
    lock (R2-017, R2-078). Where stdin cannot be waited on (Windows consoles),
    it is a plain ``input()``.
    """
    stream = sys.stdin if stdin is None else stdin
    try:
        fd = stream.fileno()
        select.select([fd], [], [], 0)
    except (AttributeError, ValueError, OSError, TypeError):
        return input(prompt)
    sys.stdout.write(prompt)
    sys.stdout.flush()
    ready, _, _ = select.select([fd], [], [], question_timeout() if timeout is None else timeout)
    if not ready:
        raise QuestionTimeout()
    line = stream.readline()
    if not line:
        raise EOFError()
    return line.rstrip("\r\n")


def _reader(reader):
    return timed_input if reader is None or reader is input else reader


def _gave_up(error: BaseException, out) -> None:
    if isinstance(error, QuestionTimeout):
        print(f"\n  No answer in {question_timeout():g}s: skipped, nothing changed.", file=out, flush=True)
    else:
        print("", file=out)


def interactive(args, *, resident: bool = False, stdin=None) -> bool:
    """May this ``check --fix`` ask questions? Only a terminal, never ``-y``, JSON or the resident pair."""
    if not getattr(args, "fix", False) or resident or getattr(args, "yes", False) or getattr(args, "json", False):
        return False
    if assume_yes_from_env():
        return False
    stream = sys.stdin if stdin is None else stdin
    try:
        return bool(stream.isatty())
    except (AttributeError, ValueError):
        return False


def ask(
    question: str,
    options: Sequence[Tuple[str, str]],
    default: str,
    *,
    intro: Sequence[str] = (),
    skip: bool = True,
    aliases: Optional[Mapping[str, str]] = None,
    reader: Optional[Callable[[str], str]] = None,
    stream=None,
) -> Optional[str]:
    """The key of the chosen option, ``default`` on Enter, None for a skip, end of input, no answer
    within ``question_timeout()`` or three wrong answers. ``yes``/``no`` answer ``y``/``n``, and each
    of ``aliases`` (spaces ignored) its key."""
    out = stream or sys.stderr
    reader = _reader(reader)
    keys = [key for key, _label in options]
    lines = ["", f"? {question}", *(f"  {line}" for line in intro)]
    lines += [f"  [{key}] {label}" for key, label in options]
    if skip:
        lines.append(f"  [{SKIP}] skip: change nothing")
    print("\n".join(lines), file=out, flush=True)
    for _attempt in range(3):
        try:
            answer = str(reader(f"  Choice [{default}]: ")).strip().lower()
        except (EOFError, KeyboardInterrupt) as error:
            _gave_up(error, out)
            return None
        if not answer:
            return default
        alias = {**_ALIASES, **(aliases or {})}.get(answer.replace(" ", ""))
        if answer not in keys and alias in keys + ([SKIP] if skip else []):
            answer = alias
        if skip and answer == SKIP:
            return None
        if answer in keys:
            return answer
        print(f"  Answer {', '.join(keys)}{' or ' + SKIP if skip else ''}.", file=out)
    return None


def ask_text(prompt: str, check: Callable[[str], str], *, reader=None, stream=None) -> Optional[str]:
    """A typed value that ``check`` accepts (it returns an error, or ``""``); None when left empty or unanswered."""
    out = stream or sys.stderr
    reader = _reader(reader)
    for _attempt in range(3):
        try:
            value = " ".join(str(reader(prompt)).split())
        except (EOFError, KeyboardInterrupt) as error:
            _gave_up(error, out)
            return None
        if not value:
            return None
        problem = check(value)
        if not problem:
            return value
        print(f"  {problem}", file=out)
    return None
