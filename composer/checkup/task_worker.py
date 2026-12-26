"""DjangoLux's worker service (stack schema 5): the check for it, when it may be added, and which step check --fix takes."""

from pathlib import Path
from typing import Any, Dict, Optional, Tuple

from .. import worker_migration
from ..agent_installer import version_text
from .findings import _result, FAIL, OK


class TaskWorkerMixin:
    def _worker_gate(self) -> Tuple[bool, str]:
        """``(ready, why not)``: may ``worker`` be added to this stack now?

        Only once the stack's DjangoLux has ``dlux_worker``, or ``worker`` would
        crash-loop: the image the Compose files name when Docker has it (pulled
        or built, not deployed yet), the running release, or in development
        (``-d``, built from the project source) the version the project requires.
        """
        if getattr(self, "_worker_gate_cache", None) is not None:
            return self._worker_gate_cache
        floor = worker_migration.WORKER_FLOOR
        minimum = version_text(floor)
        running = self._running_dlux_version()
        self._worker_running = running
        self._worker_image, configured = self._configured_dlux_version()
        self._worker_configured = configured
        declared = worker_migration.declared_dlux(Path(".")) if getattr(self, "dev_mode", False) else None
        if any(version is not None and tuple(version) >= floor for version in (running, configured, declared)):
            gate = (True, "")
        else:
            got = version_text(running) if running else "an unknown DjangoLux"
            gate = (False, (
                f"The stack runs {'DjangoLux ' + got if running else got}, which has no dlux_worker: "
                f"'worker' is added once the project image is on DjangoLux {minimum} or later and present "
                "here ('./start.sh pull', or a rebuild), or in development once the project requires it."
            ))
        self._worker_gate_cache = gate
        return gate

    def _worker_fix_plan(self, needs_init_containers: bool, init_containers_blocked: str) -> Tuple[str, str]:
        """``(step, blocked)`` for ``check --fix``: step is ``"add"`` (worker),
        ``"finish"`` (development override or stamps) or ``""``. Quiet on a stack
        whose DjangoLux has no worker yet: nothing is wrong with it."""
        pending = worker_migration.pending(".", self._maintenance_compose_files())
        services = set(self.services)
        if not pending["compose"]:
            # The base file has worker: what is left is the development override
            # or the stamps, neither of which needs the version gate.
            finish = "worker" in services and (pending["dev"] or pending["stamp"])
            return ("finish" if finish else ""), ""
        ready, _why = self._worker_gate()
        if not ready:
            return "", ""
        if "dlux-updater" in services:
            if needs_init_containers:
                return "add", ""
            return "", (
                "'worker' is added once 'dlux-updater' is retired into init containers"
                + (f": {init_containers_blocked}" if init_containers_blocked else ".")
            )
        try:
            preview = worker_migration.preview(".", self._maintenance_compose_files())
        except Exception as exc:
            return "", f"Cannot add the worker service: {exc}"
        return ("add" if preview["files"] else ""), ""

    def _check_task_worker(self) -> Optional[Dict[str, Any]]:
        """Does DjangoLux have its ``worker`` service (stack schema 5)?"""
        services = set(self.services)
        if "worker" in services:
            running = self._running_dlux_version()
            if running is not None and tuple(running) < worker_migration.WORKER_FLOOR:
                # image-floor reports it: this DjangoLux has no dlux_worker.
                return None
            return _result(OK, "task-worker", "DjangoLux's tasks run in the worker service (stack schema 5).")
        if "celery" not in services:
            return None
        ready, why = self._worker_gate()
        running = self._worker_running
        if ready and running is not None and tuple(running) >= worker_migration.WORKER_FLOOR:
            return _result(
                FAIL,
                "task-worker",
                f"DjangoLux {version_text(running)} runs its tasks in a 'worker' service, which this "
                "stack does not have, so they are queued and never run: scheduled backups and jobs stop.",
                fix="Run './start.sh check --fix' to add it (stack schema 5), then deploy.",
            )
        configured = getattr(self, "_worker_configured", None)
        if ready and configured is not None and tuple(configured) >= worker_migration.WORKER_FLOOR:
            return _result(
                OK,
                "task-worker",
                f"No 'worker' service yet; {self._worker_image}, the image this stack is set to run, has "
                f"DjangoLux {version_text(configured)}, which runs its tasks there: run "
                "'./start.sh check --fix' (stack schema 5) before deploying it.",
            )
        if ready:
            return _result(
                OK,
                "task-worker",
                "No 'worker' service yet; the project requires a DjangoLux that runs its tasks there, so "
                "'./start.sh check --fix' adds it (stack schema 5). Rebuild with './start.sh -d -b' afterwards.",
            )
        return _result(OK, "task-worker", f"celery runs DjangoLux's tasks (stack schema 4 layout). {why}")
