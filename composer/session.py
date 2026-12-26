"""Keep a run alive when its terminal goes away.

Closing a terminal delivers SIGHUP to the foreground process group, which used
to abort a deploy midway: containers half-recreated, health checks and
post-start hooks skipped. Composer ignores the hangup, moves its console output
to a log file and finishes the run in the background. SIGINT (Ctrl+C) is left
untouched, so an explicit cancel still stops the run.
"""

import os
import signal
import stat
import sys
from typing import Optional

from . import request_files

DEFAULT_DETACH_LOG = "composer-detached.log"

_detached = False
_detach_log: Optional[str] = None


def terminal_detached() -> bool:
    """True once the controlling terminal went away and the run kept going."""
    return _detached


def plain_output() -> bool:
    """True when stdout cannot be repainted: the terminal went away, or stdout is
    a file or a pipe. Progress and frames are then appended as plain lines, with
    no ``ESC[2K`` erase, cursor move or carriage-return redraw."""
    if _detached:
        return True
    try:
        return not sys.stdout.isatty()
    except (AttributeError, ValueError):
        return True


def detach_log_path() -> Optional[str]:
    return _detach_log


def resolve_detach_log() -> str:
    return (
        os.environ.get("COMPOSER_DETACH_LOG")
        or os.environ.get("COMPOSER_LOG_FILE")
        or DEFAULT_DETACH_LOG
    )


def open_detach_log(path: str) -> Optional[int]:
    """A descriptor for ``path``; the console log other services can reach is opened as every line to it is.

    Never a pipe there: the run would end, or wait for good, with whoever reads it.
    """
    if path == os.environ.get("COMPOSER_LOG_FILE"):
        descriptor = request_files.open_log(path)
        if descriptor is not None and stat.S_ISFIFO(os.fstat(descriptor).st_mode):
            os.close(descriptor)
            return None
        return descriptor
    try:
        return os.open(path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
    except OSError:
        return None


def install_hangup_guard() -> bool:
    """Ignore terminal hangups for the rest of the process.

    Returns True when the guard is active (POSIX, main thread).
    """
    hangup = getattr(signal, "SIGHUP", None)
    if hangup is None:
        return False
    try:
        signal.signal(hangup, _on_hangup)
    except (OSError, ValueError):
        return False
    # A detached process writing to (or reading from) the old terminal would
    # otherwise be stopped by the kernel instead of continuing.
    for name in ("SIGTTIN", "SIGTTOU"):
        stop_signal = getattr(signal, name, None)
        if stop_signal is None:
            continue
        try:
            signal.signal(stop_signal, signal.SIG_IGN)
        except (OSError, ValueError):
            pass
    return True


def restore_default_signals() -> None:
    """Child-side reset for commands that are meant to die with the terminal."""
    for name in ("SIGHUP", "SIGTTIN", "SIGTTOU"):
        child_signal = getattr(signal, name, None)
        if child_signal is None:
            continue
        try:
            signal.signal(child_signal, signal.SIG_DFL)
        except (OSError, ValueError):
            pass


def _on_hangup(signum, frame):
    global _detached, _detach_log

    if _detached:
        return
    _detached = True
    _detach_log = _redirect_console(resolve_detach_log())

    target = _detach_log or os.devnull
    try:
        # Not print(): the signal may have come in the middle of one, and a stream refuses a second write.
        os.write(1, (
            f"\nTerminal closed — composer keeps running detached (pid {os.getpid()}).\n"
            f"Console output continues in {target}.\n"
        ).encode("utf-8", "replace"))
    except OSError:
        pass


def _redirect_console(path: str) -> Optional[str]:
    """Point stdout/stderr at ``path`` and stdin at /dev/null.

    The old terminal is gone, so every further write would fail with EIO and
    every read would spin on EOF.
    """
    resolved: Optional[str] = path
    handle = open_detach_log(path)
    if handle is None:
        resolved = None
        try:
            handle = os.open(os.devnull, os.O_WRONLY)
        except OSError:
            return None

    for stream in (sys.stdout, sys.stderr):
        try:
            stream.flush()
        except (OSError, ValueError, RuntimeError):
            pass

    try:
        os.dup2(handle, 1)
        os.dup2(handle, 2)
    except OSError:
        resolved = None
    finally:
        os.close(handle)

    try:
        null_in = os.open(os.devnull, os.O_RDONLY)
    except OSError:
        return resolved
    try:
        os.dup2(null_in, 0)
    except OSError:
        pass
    finally:
        os.close(null_in)

    return resolved


def _reset_for_tests() -> None:
    global _detached, _detach_log

    _detached = False
    _detach_log = None
