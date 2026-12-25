"""The result an update or rollback returns, and the wrapper that runs either under the volume's operation lock."""

from __future__ import annotations

import contextlib
import functools
from dataclasses import dataclass, field
from typing import List

from ..dlux_runtime import DluxRuntimeError
from ..failure_hints import failure_reason


@dataclass
class PackageUpdateResult:
    ok: bool
    version: str = ""
    previous_version: str = ""
    rolled_back: bool = False
    # Set when the rollback itself did not come back healthy. The deployment
    # needs an operator; nothing automatic can be trusted to fix it.
    critical: bool = False
    message: str = ""
    steps: List[str] = field(default_factory=list)
    # A failure in full: the services' state and logs. For the terminal and the
    # administrators; not part of ``as_dict``, which goes where anyone may read.
    detail: str = ""

    def as_dict(self) -> dict:
        return {
            "ok": self.ok,
            "version": self.version,
            "previous_version": self.previous_version,
            "rolled_back": self.rolled_back,
            "critical": self.critical,
            "message": self.message,
            "steps": list(self.steps),
        }


def _noop(_message: str) -> None:
    return None


def _why(detail, otherwise: str) -> str:
    """A failure's reason as a sentence."""
    reason = failure_reason(detail) or otherwise
    return reason if reason.endswith((".", "!", "?", "…")) else f"{reason}."


def _stepper(steps, say, on_step):
    """``step(name, message)``: record a step, say it, and tell ``on_step``."""

    def step(name: str, message: str = "") -> None:
        steps.append(name)
        say(message or name)
        if on_step is not None:
            on_step(name, message)

    return step


def _exclusive(operation):
    """Run an update or rollback under the runtime volume's operation lock.

    A second operation is refused at once with nothing changed, rather than
    queued: the first one's outcome may make it pointless or wrong.
    """

    @functools.wraps(operation)
    def run(runtime, *args, **kwargs):
        with contextlib.ExitStack() as held:
            try:
                held.enter_context(runtime.package_operation_lock())
            except DluxRuntimeError as exc:
                return PackageUpdateResult(ok=False, message=str(exc))
            return operation(runtime, *args, **kwargs)

    return run
