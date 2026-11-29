"""The optional ``check`` after a healthy deploy (``--post-check``, ``COMPOSER_POST_CHECK``).

Off unless asked for. ``report`` runs ``check`` and changes nothing; ``fix``
runs ``check --fix -y``, which can rewrite stack files and recreate services, so
it is its own opt-in. The check runs as its own ``composer check`` process once
the deploy has finished and released the project lock, exactly as an operator
running ``./start.sh check`` next would see it.
"""

import os
import subprocess
import sys
from typing import Callable, List, Mapping, Optional

ENV_KEY = "COMPOSER_POST_CHECK"
OFF, REPORT, FIX = "off", "report", "fix"
MODES = (OFF, REPORT, FIX)

# The deploy finished healthy but the check reported a FAIL (or could not run).
# Composer's 3 already means "needs a human, do not retry"; a deploy retried
# over a failing check would fail it again.
EXIT_CHECK_FAILED = 3
EXIT_INTERRUPTED = 130

# The resident pair inherits the secrets file's values (and with them this
# variable): its update children and the executor never run the check.
RESIDENT_MARKERS = ("COMPOSER_IN_EXECUTOR", "COMPOSER_OPERATION_ID")


class PostCheckError(ValueError):
    pass


def resolve(flag: Optional[str], environ: Mapping[str, str]) -> str:
    """The mode for this run: a flag wins, then ``COMPOSER_POST_CHECK``, else off.

    An unknown value is refused before anything is deployed: a typo must not
    let a pipeline pass without the check it asked for.
    """
    if flag:
        return flag
    if any(environ.get(marker) for marker in RESIDENT_MARKERS):
        return OFF
    raw = (environ.get(ENV_KEY) or "").strip().lower()
    if not raw:
        return OFF
    if raw not in MODES:
        raise PostCheckError(
            f"{ENV_KEY}={raw!r} is not one of {', '.join(MODES)}; nothing was deployed. "
            f"Set it to 'report' (check, change nothing), 'fix' (check --fix -y) or 'off'."
        )
    return raw


def check_argv(mode: str, compose_file: Optional[str] = None, dev: bool = False) -> List[str]:
    argv = [sys.executable, "-m", "composer", "check"]
    if compose_file:
        argv.extend(["-f", compose_file])
    if dev:
        argv.append("-d")
    if mode == FIX:
        argv.extend(["--fix", "-y"])
    return argv


def run(
    mode: str,
    compose_file: Optional[str] = None,
    dev: bool = False,
    *,
    runner: Callable[..., int] = subprocess.call,
    environ: Optional[Mapping[str, str]] = None,
) -> int:
    """Run the check for ``mode`` and return this run's exit status (0, 3 or 130)."""
    argv = check_argv(mode, compose_file, dev)
    shown = "check --fix -y" if mode == FIX else "check (report only)"
    print(f"\n🔎 Post-deploy {shown}", flush=True)
    env = dict(os.environ if environ is None else environ)
    env.pop(ENV_KEY, None)
    try:
        code = runner(argv, env=env)
    except KeyboardInterrupt:
        return EXIT_INTERRUPTED
    except OSError as exc:
        print(
            f"\n✖ The post-deploy check could not start: {exc.strerror or exc}. The deploy itself is up "
            f"and healthy; run './start.sh check' to see the stack's state.",
            file=sys.stderr,
            flush=True,
        )
        return EXIT_CHECK_FAILED
    if code == 0:
        print("\n✅ Post-deploy check passed", flush=True)
        return 0
    if code in (EXIT_INTERRUPTED, -2):
        return EXIT_INTERRUPTED
    print(
        f"\n✖ Post-deploy check failed (check exited {code}): the deploy is up and healthy, but "
        f"{'a FAIL remains after the repairs' if mode == FIX else 'the stack has a FAIL'}. "
        f"Read the results above, or run './start.sh check'.",
        file=sys.stderr,
        flush=True,
    )
    return EXIT_CHECK_FAILED
