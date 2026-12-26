"""The check before every start (``./start.sh``, ``./start.sh update``) and ``./start.sh pre-check``.

``check`` and ``check --fix`` keep a stack in step with its image, and nothing ran
them on a start: a deploy learned that its stack files were behind when the new
containers failed, with the old ones already gone. This stage runs after the pull
and the downgrade guard and before anything is recreated, against the image that is
about to run:

1. **Repair** what is safe (``_STEPS``): generated, unedited parts of the stack files
   that ``check --fix`` repairs without a question, validated and archived as there,
   so the stack starts once. None of them removes a service, recreates the database
   or changes who may see what.
2. **Stop**, exit 2, on what is certain to fail, with the running site untouched: a
   proxy file the proxy refuses, stack files older than the DjangoLux in the image can
   run on, an image that needs a newer Composer.
3. **Report** the rest. Anything not certain is a warning. Nothing is asked.

Where the repository owns the stack files (``stack_files``), step 1 only names what to
change there. The resident pair sees the project read-only and edits nothing; a stop
shows on the Updates card. ``COMPOSER_PRE_CHECK`` is ``on`` (default), ``report`` (no
repair, no stop) or ``off``; ``--no-pre-check`` skips one run, and ``--force`` turns
stops into warnings.
"""

from __future__ import annotations

import os
import sys
from pathlib import Path
from typing import Any, Callable, Dict, List, Mapping, NamedTuple, Optional, Tuple

from . import (
    agent_installer,
    dlux_key_env,
    edge,
    media_migration,
    old_dlux,
    relay_env,
    send_files,
    signin_env,
    stack_files,
    stack_layout,
    worker_migration,
)
from .post_check import RESIDENT_MARKERS
from .service_selection import scoped_service_list
from .stack_cleanup import NOT_JUDGED, StackCleanupError

ENV_KEY = "COMPOSER_PRE_CHECK"
ON, REPORT, OFF = "on", "report", "off"
MODES = (ON, REPORT, OFF)
EXIT_REFUSED = 2


class PreCheckError(ValueError):
    pass


def resolve(skip: bool, environ: Mapping[str, str]) -> str:
    """The mode for this run. An unknown value is refused before anything is deployed."""
    if skip:
        return OFF
    raw = (environ.get(ENV_KEY) or "").strip().lower()
    if not raw:
        return ON
    if raw not in MODES:
        raise PreCheckError(
            f"{ENV_KEY}={raw!r} is not one of {', '.join(MODES)}; nothing was deployed. Set it to 'on' (repair, and stop "
            "on what is certain to fail), 'report' (only say so) or 'off'."
        )
    return raw


class Step(NamedTuple):
    """One safe repair: its key in ``stack_files.REPAIRS``, what it would change, and the change."""

    key: str
    files: Callable[[Any], List[str]]
    apply: Callable[[Any], Dict[str, Any]]


def _compose(launcher) -> List[str]:
    return launcher._maintenance_compose_files()


def _worker_files(launcher) -> List[str]:
    launcher._worker_gate_cache = None
    step, _blocked = launcher._worker_fix_plan(False, "")
    return worker_migration.preview(".", _compose(launcher))["files"] if step else []


def _header_files(launcher) -> List[str]:
    state = media_migration.inspect(Path("."), _compose(launcher))
    # Closing public stored files is the operator's decision: check --fix says what it hides.
    return [] if state["exposed"] else state["hardenable"]


def _on_dlux(launcher, floor, files: List[str]) -> List[str]:
    """``files``, when the stack runs or is about to run DjangoLux ``floor``. Asked last: it can take a container."""
    return files if files and launcher._stack_on_dlux(floor) else []


_STEPS: Tuple[Step, ...] = (
    Step("needs_agent_block_migration", lambda l: agent_installer.drop_stale_masks(".", _compose(l))["files"],
         lambda l: agent_installer.drop_stale_masks(".", _compose(l), apply=True, environment=l._compose_env_with_secrets())),
    Step("needs_worker", _worker_files,
         lambda l: worker_migration.migrate(".", _compose(l), environment=l.build_compose_env())),
    Step("media_headers", _header_files,
         lambda l: media_migration.migrate(".", _compose(l), environment=l.build_compose_env())),
    Step("relay_env_files", lambda l: relay_env.inspect(Path("."), _compose(l))["files"],
         lambda l: relay_env.migrate(".", _compose(l), environment=l.build_compose_env())),
    Step("dlux_key_files",
         lambda l: _on_dlux(l, dlux_key_env.FLOOR, dlux_key_env.preview(".", _compose(l))["files"]),
         lambda l: dlux_key_env.migrate(".", _compose(l), environment=l._compose_env_with_secrets())),
    Step("signin_env_files",
         lambda l: _on_dlux(l, signin_env.FLOOR, signin_env.preview(".", _compose(l), l._compose_env_with_secrets())["files"]),
         lambda l: signin_env.migrate(".", _compose(l), l._compose_env_with_secrets())),
    Step("https_files", lambda l: edge.inspect(".", _compose(l), l._compose_env_with_secrets())["files"],
         lambda l: edge.migrate(".", _compose(l), l._compose_env_with_secrets())),
    Step("send_files",
         lambda l: _on_dlux(l, send_files.FLOOR, send_files.preview(".", _compose(l))["files"]),
         lambda l: send_files.migrate(".", _compose(l), environment=l.build_compose_env())),
    Step("stamp_repair", lambda l: stack_layout.preview(".", _compose(l))["files"],
         lambda l: stack_layout.repair(".", _compose(l), environment=l.build_compose_env())),
)
_REFUSALS = (OSError, ValueError, KeyError, StackCleanupError)
#: Steps that can change a schema stamp. On a stack whose database shares the app's
#: ``x-environment`` block (DjangoLux before 1.15.4), that recreates Postgres.
_RESTAMPING = frozenset({"needs_worker", "send_files", "stamp_repair"})
#: Steps that add lines to that block, which carries no stamp before DjangoLux 1.11.
_SHARING = frozenset({"relay_env_files"})
DATABASE = "db"


def _left_undone(pending, mode: str) -> str:
    return (f"Not up to date: {stack_files.describe(pending)}. A start leaves it so while {ENV_KEY} is {mode}; "
            "'./start.sh check --fix' does it.")


class PreCheckMixin:
    pre_check_mode = OFF
    skip_pre_check = False

    def resolve_pre_check(self) -> None:
        """Settle the mode before the deploy starts; an unknown value exits 2."""
        if self.down_mode or self.restart_mode or self.pull_only_mode or self.pin_resident is not None:
            return
        # What -d and -b start is built from the source, and no image says what it needs.
        if self.dev_mode or self.build_images:
            return
        try:
            self.pre_check_mode = resolve(self.skip_pre_check, os.environ)
        except PreCheckError as exc:
            print(f"✖ {exc}", file=sys.stderr)
            sys.exit(2)

    def _pre_check_resident(self) -> bool:
        return self.gate_enabled() or any(os.environ.get(marker) for marker in RESIDENT_MARKERS)

    def restamp_restarts_database(self) -> bool:
        """Would a new schema stamp recreate a database this start otherwise leaves running?

        Not when the start recreates it anyway (a new ``WEB_IMAGE`` is in the same
        block), nor when it does not run yet. Unreadable counts as yes.
        """
        services = (self.compose_config_json() or {}).get("services") or {}
        shared = (services.get(DATABASE) or {}).get("environment") or {}
        return "DLUX_STACK_SCHEMA" in shared and self._start_leaves_database_running()

    def shared_block_restarts_database(self) -> bool:
        """The same for a new line in ``x-environment``: does the database merge that block?"""
        config = self.compose_config_json() or {}
        block = config.get("x-environment") or {}
        environment = ((config.get("services") or {}).get(DATABASE) or {}).get("environment") or {}
        return bool(block) and set(block) <= set(environment) and self._start_leaves_database_running()

    def _restarts_database(self, key: str, judged: Dict[str, bool]) -> bool:
        """Would this step do that? ``judged`` keeps the answers of one run, because each asks Docker.

        A missing ``worker`` that the image about to run needs is not held back for it: without
        ``worker`` that image has nothing to run its tasks, and the database is back in seconds.
        """
        if key == "needs_worker" and self._image_needs_worker(judged):
            return False
        if key in _RESTAMPING:
            if "stamp" not in judged:
                judged["stamp"] = self.restamp_restarts_database()
            return judged["stamp"]
        if key in _SHARING:
            if "block" not in judged:
                judged["block"] = self.shared_block_restarts_database()
            return judged["block"]
        return False

    def _image_needs_worker(self, judged: Dict[str, bool]) -> bool:
        if "image" not in judged:
            judged["image"] = old_dlux.runs_celery_only(".", _compose(self)) and bool(self.stack_gate_finding())
        return judged["image"]

    def _start_leaves_database_running(self) -> bool:
        if getattr(self, "guard_started_db", "") == DATABASE:
            # The downgrade guard started it a moment ago, from these files, to read it: nobody uses it yet.
            return False
        ok, out, _ = self.run_docker_compose(["ps", "-q", DATABASE], timeout=15)
        containers = (out or "").split() if ok else []
        if not containers:
            return not ok
        ok, out, _ = self.run_docker_compose(["config", "--hash", DATABASE], timeout=15)
        wanted = (out or "").split()[-1] if ok and (out or "").split() else ""
        ok, out, _ = self.run_command(
            ["docker", "inspect", "--format", '{{ index .Config.Labels "com.docker.compose.config-hash" }}', containers[0]],
            timeout=15,
        )
        runs = (out or "").strip() if ok else ""
        return not wanted or not runs or wanted == runs

    def safe_repairs(self) -> Dict[str, List[str]]:
        """``{step: files}``: what the safe repairs would change now. Writes nothing."""
        wanted: Dict[str, List[str]] = {}
        for step in _STEPS:
            try:
                files = step.files(self)
            except _REFUSALS:
                # check names a file it cannot read or recognise; a start is not the place.
                files = []
            if files:
                wanted[step.key] = list(files)
        return wanted

    def apply_safe_repairs(self) -> Tuple[Dict[str, List[str]], List[str], List[str]]:
        """``(done, refused, held)``, one step after the other, because each reads the files the one before it left.

        ``held``: the steps left out because they would restart the database.
        """
        done: Dict[str, List[str]] = {}
        refused: List[str] = []
        held: List[str] = []
        judged: Dict[str, bool] = {}
        for step in _STEPS:
            try:
                if not step.files(self):
                    continue
                if self._restarts_database(step.key, judged):
                    held.append(step.key)
                    continue
                outcome = step.apply(self)
            except _REFUSALS as exc:
                refused.append(f"{stack_files.describe([step.key])}: {exc}")
                continue
            if outcome.get("applied"):
                done[step.key] = list(outcome.get("files") or [])
        return done, refused, held

    def certain_failures(self) -> Tuple[List[str], List[str]]:
        """``(stops, warnings)`` for the files as they are and the image that is about to run."""
        stops: List[str] = []
        warnings: List[str] = []
        proxy = self._check_proxy_config()
        if proxy is not None and proxy["level"] == "fail":
            stops.append(f"{proxy['message']} {proxy.get('fix') or ''}".strip())
        elif proxy is not None and NOT_JUDGED in proxy["message"]:
            warnings.append(proxy["message"])
        behind = self.stack_gate_finding()
        if behind and not getattr(self, "force", False):
            layout, _why = stack_layout.layout_schema(Path("."), self._maintenance_compose_files())
            stamped = (getattr(self, "gate_stack_schema", None) or {}).get("deployed") or 0
            # Below schema 4 the way on is to deploy the new image first (docs/stack-migrations.md).
            (stops if layout is not None and min(layout, stamped) >= 4 else warnings).append(behind)
        floor = self.composer_floor_finding()
        if floor:
            stops.append(floor)
        return stops, warnings

    def run_pre_check(self) -> Tuple[bool, str]:
        """The stage of a start: ``(go on, why not)``."""
        mode = self.pre_check_mode
        if mode == OFF:
            return True, ""
        forced = bool(getattr(self, "force", False))
        resident = self._pre_check_resident()
        repository = stack_files.in_repository(".")
        edits = mode == ON and not forced and not resident and not repository
        held: List[str] = []
        if edits and not scoped_service_list(self.up_service):
            done, refused, held = self.apply_safe_repairs()
            for key, files in done.items():
                line = f"Brought {stack_files.describe([key])} up to date before the start: {', '.join(files)}."
                print(f"🔧 {line} The originals are under .xclude/composer-check/.")
                self.append_console(line)
            for why in refused:
                self.warn_operator(f"Not repaired before the start: {why}")
            if held:
                self.warn_operator(
                    f"Left for later, because it would restart the database: {stack_files.describe(held)}. It comes with "
                    "the next new image, or now with './start.sh check --fix'."
                )
            if done:
                self.discover_services(silent=True)
        elif repository and not resident:
            pending = self.safe_repairs()
            if pending:
                self.warn_operator(
                    f"The repository owns the stack files and lacks {stack_files.describe(pending, repository=True)}. "
                    f"{stack_files.IN_THE_REPOSITORY}"
                )
        elif mode == REPORT and not resident and not scoped_service_list(self.up_service):
            pending = self.safe_repairs()
            if pending:
                self.warn_operator(_left_undone(pending, mode))
        stops, warnings = self.certain_failures()
        if _RESTAMPING & set(held):
            # The running image on the files it runs on now: no reason to refuse it.
            warnings += [stop for stop in stops if stop.startswith("Stack gate")]
            stops = [stop for stop in stops if not stop.startswith("Stack gate")]
        for warning in warnings:
            self.warn_operator(warning)
        if not stops:
            return True, ""
        if mode == REPORT or forced:
            for stop in stops:
                self.warn_operator(stop)
            return True, ""
        return False, (
            "Not started, because it is certain to fail. What runs now was left as it is:\n"
            + "\n".join(f"   ✖ {stop}" for stop in stops)
            + "\n   './start.sh pre-check' repeats this check without starting; --no-pre-check starts anyway."
        )

    def handle_pre_check(self, argv) -> int:
        """``./start.sh pre-check``: what the next start would repair, warn about or refuse. Changes nothing."""
        from .cli import parse_pre_check_args

        args = parse_pre_check_args(argv)
        try:
            mode = resolve(False, os.environ)
        except PreCheckError as exc:
            print(f"✖ {exc}\n✖ A start would be refused.", file=sys.stderr)
            return EXIT_REFUSED
        if args.dev:
            print("✅ A development start (-d) is not checked: it is built from the source.")
            return 0
        self.compose_file = args.file
        self.resolve_active_compose_files()
        self.discover_services(silent=True)
        with self._deployment_environment() as (ready, why):
            if not ready:
                print(f"✖ {why}", file=sys.stderr)
                return EXIT_REFUSED
            if not self.discover_services(silent=True):
                print("✖ Compose cannot read the stack files; './start.sh check' says why.", file=sys.stderr)
                return EXIT_REFUSED
            image, services = self.app_image_target()
            if image and services and self.image_labels(image) is None:
                print(f"Fetching {image}, which is not here yet...")
                self.run_docker_compose(["pull", "--quiet", services[0]], timeout=900)
            pending = self.safe_repairs()
            judged: Dict[str, bool] = {}
            later = [key for key in pending if self._restarts_database(key, judged)]
            stops, warnings = self.certain_failures()
        repository = stack_files.in_repository(".")
        if pending and repository:
            print(f"⚠ The repository lacks {stack_files.describe(pending, repository=True)}. {stack_files.IN_THE_REPOSITORY}")
        elif pending and mode != ON:
            print(f"⚠ {_left_undone(pending, mode)}")
        elif pending:
            now = [key for key in pending if key not in later]
            if now:
                print(f"🔧 The start brings these up to date first: {stack_files.describe(now)}.")
            if later:
                print(f"⚠ Left for later, because it would restart the database: {stack_files.describe(later)}. It comes "
                      "with the next new image, or now with './start.sh check --fix'.")
        for warning in warnings:
            print(f"⚠ {warning}")
        fixable = bool(pending) and not repository and mode == ON
        for stop in stops:
            # The start repairs first and judges after it.
            settled = fixable and stop.startswith("Stack gate") and "needs_worker" in pending
            print(f"🔧 Settled by that: {stop}" if settled else f"✖ {stop}", file=sys.stdout if settled else sys.stderr)
            if settled:
                continue
            self._pre_check_refused = True
        if getattr(self, "_pre_check_refused", False) and mode != ON:
            print(f"⚠ A start would go ahead and fail: {ENV_KEY} is {mode}, so nothing stops it.", file=sys.stderr)
            return 0
        if getattr(self, "_pre_check_refused", False):
            print("✖ A start would be refused.", file=sys.stderr)
            return EXIT_REFUSED
        print("✅ A start would go ahead.")
        return 0
