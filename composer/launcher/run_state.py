"""What one run of the launcher knows and holds: its settings, the active Compose files, the project's operation lock, and what is undone when it ends."""

import os
import sys
from pathlib import Path
from typing import Dict, List, Optional

from .. import post_check
from ..constants import IDLE
from ..progress import PullProgress
from ..service_selection import scoped_service_list
from ..session import plain_output
from ..version import read_composer_version


class RunStateMixin:
    """The settings of one run, its operation lock and its cleanup."""

    def __init__(self):
        self.app_url = "http://localhost"
        self.composer_version = read_composer_version()
        self.loaded_secrets: List[str] = []
        self.debug_mode = False
        # `-nm`: the hook still runs, the migrator just skips schema work and
        # still collects static. Distinct from skip_post_start, which suppresses
        # the hook entirely for runs that do not target the application service.
        self.no_migrate = False
        self.skip_config = False
        self.skip_post_start = False
        self.force_makemigrations = False
        self.secrets_source = None
        self.compose_file = None
        self.active_compose_files: List[str] = []
        self.dev_mode = False
        self.target_app = None
        self.update_images = False
        self.pull_only_mode = False
        self.pull_service = None
        self.up_service = None
        # `agent update` pins the channel's signed release before it pulls.
        self.pin_resident: Optional[Dict[str, bool]] = None
        # The pinned Composer image is already on this host, so `agent update` needs no registry.
        self.resident_image_ready = False
        self.post_check_flag: Optional[str] = None
        self.post_check_mode = post_check.OFF
        self.post_check_due = False
        self.restart_mode = False
        self.restart_service = None
        self.restart_services: List[str] = []
        self.down_mode = False
        self.down_volumes = False
        self.down_services: List[str] = []
        self.stop_command = "stop"
        self.purge = False
        self.assume_yes = False
        self.last_progress_text = ""
        self.last_progress_label = ""
        self.pull_progress = PullProgress()
        self.last_runtime_diagnostic = ""
        #: COMPOSER_EXCLUDE_SERVICES leaves no service of this stack; one named on the command line still counts.
        self.all_excluded = False
        self.last_render_line_count = 0
        self.compose_runtime_override: Optional[Path] = None
        self.build_images = False

        # Status reporting (phase 1) — opt-in via --status-file / COMPOSER_STATUS_FILE.
        self.status_file: Optional[str] = None
        # Console log — opt-in via COMPOSER_LOG_FILE (set by `composer agent watch`).
        self.log_file: Optional[str] = None
        # Version gate (phase 2) — opt-in via COMPOSER_ACTIVE_VERSION_FILE.
        self.force = False
        self.version_label: Optional[str] = None
        self.active_version_file: Optional[str] = None
        self.active_version_key: Optional[str] = None
        self.gate_images: List[str] = []
        self.gate_target_version: Optional[str] = None
        self.gate_active_version: Optional[str] = None
        # Service the runtime-release verdict is asked in, and what it answered.
        self.runtime_gate_service: Optional[str] = None
        self.gate_runtime_verdict: Optional[str] = None
        self.exclude_services: List[str] = []

        self.sections = {
            "secrets": IDLE,
            "pull": IDLE,
            "compose": IDLE,
            "health": IDLE,
            "post_start": IDLE,
        }

        self.services: List[str] = []
        self.monitored_services: List[str] = []
        self.service_state: Dict[str, str] = {}

    def cleanup(self):
        for k in self.loaded_secrets:
            os.environ.pop(k, None)
        self.remove_runtime_compose_override()

    def release_project_lock(self) -> None:
        stack = getattr(self, "_lock_stack", None)
        if stack is not None:
            self._lock_stack = None
            stack.close()

    def lock_command(self) -> str:
        """What this run is, as another run's lock refusal names it."""
        if self.pin_resident is not None:
            return "composer agent update"
        if self.down_mode:
            return f"composer {self.stop_command.lstrip('-')}"
        if self.restart_mode:
            return "composer restart"
        if self.update_images:
            return "composer update"
        return "composer up (./start.sh)"

    def take_project_lock(self) -> None:
        """Hold the project's operation lock for the rest of this run, or exit naming its holder.

        Deploys, updates, restarts, stops, `check --fix` and the Operations
        applies share it (``check_lock``): two of them at once recreated the same
        containers under each other (R2-016, R2-079). A pull changes no
        container and does not take it.
        """
        from contextlib import ExitStack

        from .. import check_lock

        if self.pull_only_mode:
            return
        stack = ExitStack()
        try:
            previous = stack.enter_context(check_lock.hold(".", command=self.lock_command()))
        except check_lock.CheckFixLockError as exc:
            stack.close()
            self.write_status("failed", error=str(exc))
            print(f"\n✖ {exc}", file=sys.stderr, flush=True)
            sys.exit(1)
        self._lock_stack = stack
        if previous and not self.down_mode:
            whole = not (self.restart_mode or self.pin_resident is not None or scoped_service_list(self.up_service))
            self.warn_operator(
                f"The previous {check_lock.describe(previous)} was stopped before it finished, so it may have "
                "left a service half-recreated. "
                + ("This run deploys every service again." if whole else "Run './start.sh' to deploy every service again.")
            )

    def handle_interrupt(self):
        if (self.last_render_line_count or self.last_progress_text) and not plain_output():
            print("\r\033[2K", end="")
        print("\nInterrupted by user. Exiting cleanly.", flush=True)

    def resolve_active_compose_files(self):
        """Populate self.active_compose_files from self.compose_file/self.dev_mode."""
        if self.compose_file:
            self.active_compose_files = [self.compose_file]
            return
        base_file = "compose.yml"
        if not Path(base_file).exists() and Path("docker-compose.yml").exists():
            base_file = "docker-compose.yml"
        self.active_compose_files = [base_file]
        if self.dev_mode:
            self.active_compose_files.append("compose.dev.yml")
