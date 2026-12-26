"""One run of check: the lock, every finding in its order, the repairs, the report and the exit code."""

import copy
import stat
import sys
import time
from pathlib import Path
from typing import Any, Dict, List, Tuple

from .. import check_lock, guidance, stack_files, stack_owner
from ..secrets_manager import PLAINTEXT_ENV_CANDIDATES
from .findings import _ICONS, _result, _stopped, FAIL, OK, panel_exit, repair_trouble, WARN

# In-container doctor invoked by `check --deep`. DjangoLux owns the deep,
# app-level checks; composer only relays them. Overridable so the seam does not
# hard-code a DLUX command name.
DEFAULT_DEEP_SERVICE = "web"
DEFAULT_DEEP_COMMAND = "python manage.py dlux_doctor"

#: Seconds after which a temporary file beside a stack file is no running operation's.
LEFTOVER_AGE = 600


class CheckRunMixin:
    """collect_checkup() and run_checkup(), the two entry points."""

    def _run_deep(self, service: str, command: str) -> Dict[str, Any]:
        argv = command.split()
        argv = self.supervised_prefix(service, argv) + argv
        ok, out, err = self.run_docker_compose(["exec", "-T", service] + argv, timeout=120)
        detail = (out or err or "").strip()
        if ok:
            return _result(OK, "deep", f"In-container doctor ({service}: {command}) passed.\n{detail}".rstrip())
        return _result(
            WARN,
            "deep",
            f"In-container doctor ({service}: {command}) unavailable or reported issues.\n{detail}".rstrip(),
            fix="Ensure the service is running and provides the deep-check command (override with --deep-command).",
        )

    def collect_checkup(self, args) -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]]]:
        """Run the checks (and any fixes ``args`` asks for) and return them.

        Split out of ``run_checkup`` so a caller that is not a terminal — the
        deployment executor answering DjangoLux's Operations card — gets the same
        results without the printing, and without a second list of checks that
        could drift from this one.

        A run that changes something (``--fix``, ``--beta``, ``--stable``) holds the
        project's operation lock (``check_lock``): beside a deploy or another such run
        it is refused before it reads anything, and a run that was killed is
        reported by the next. A plain ``check`` never takes it.
        """
        self._fix_summary = None
        channel = self._requested_channel(args)
        if not getattr(args, "fix", False) and not channel:
            return self._collect_checkup(args)
        command = check_lock.CHECK_FIX if getattr(args, "fix", False) else f"check --{channel}"
        try:
            with check_lock.hold(".", command=command) as interrupted:
                leftovers = self._clear_leftovers(everything=bool(interrupted))
                results, fixed = self._collect_checkup(args)
        except check_lock.CheckFixLockError as exc:
            return [_result(FAIL, "check-fix" if getattr(args, "fix", False) else "composer-channel-switch", str(exc))], []
        except OSError as exc:
            reading = copy.copy(args)
            reading.fix = reading.beta = reading.stable = False
            return self._collect_checkup(reading)[0], [_stopped(exc, command)]
        fixed[:0] = leftovers
        if interrupted:
            fixed.insert(0, _result(
                WARN,
                "check-fix",
                f"The previous operation ({check_lock.describe(interrupted)}) was stopped before it "
                "finished, so one of its changes may have stopped halfway. This run checked everything again; "
                "the originals of what 'check --fix' changed are under .xclude/composer-check/.",
            ))
        return results, fixed

    @staticmethod
    def _clear_leftovers(everything: bool) -> List[Dict[str, Any]]:
        """Remove the temporary copies a killed run left beside the stack files; one can hold the secrets.

        A start may be writing one now, so only old ones go unless the last run is known to have died.
        """
        removed, kept = [], []
        for folder in (".", ".proxy", ".proxy/sites", ".nginx", *sorted({str(Path(name).parent) for name in PLAINTEXT_ENV_CANDIDATES} - {"."})):
            for path in sorted(Path(folder).glob(".*.composer-*.tmp")):
                try:
                    status = path.lstat()
                    if not stat.S_ISREG(status.st_mode) or (not everything and time.time() - status.st_mtime < LEFTOVER_AGE):
                        continue
                    path.unlink()
                    removed.append(str(path))
                except OSError:
                    kept.append(str(path))
        results = []
        if removed:
            results.append(_result(
                OK, "fix:leftover-files", f"Removed {', '.join(removed)}, which a stopped run left behind.",
            ))
        if kept:
            results.append(_result(
                WARN, "fix:leftover-files", f"{', '.join(kept)}: left by a stopped run, may hold secrets, and cannot be removed.",
                fix="Delete them by hand.", manual=f"delete {', '.join(kept)}",
            ))
        return results

    @staticmethod
    def _note_stack_files_owner(results: List[Dict[str, Any]]) -> str:
        """Add the stack-files finding, when there is one; who owns the files."""
        owner, problem = stack_files.read(".")
        if problem:
            results.append(_result(
                WARN, "stack-files", f"{problem}.",
                fix=f"Write one word in {stack_files.FILENAME}, or remove the file.",
                manual=f"correct {stack_files.FILENAME}",
            ))
        elif owner == stack_files.REPOSITORY:
            results.append(_result(
                OK, "stack-files",
                f"The repository owns the stack files ({stack_files.FILENAME}): 'check --fix' repairs the server only.",
            ))
        return owner

    def _collect_checkup(self, args) -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]]]:
        self.compose_file = args.file
        self.dev_mode = args.dev
        self.resolve_active_compose_files()
        self._worker_gate_cache = None
        self._celery_probe_cache = None
        self._stored_files_way_out_cache = None
        # A confirmed --fix takes the stack's state before its first write, then
        # brings the running stack to the files it wrote (_finish_fix).
        self._capture_lifecycle = bool(getattr(args, "fix", False))
        self._fix_confirmed = False
        self._fix_baseline = None
        self._fix_restarted = set()
        self._fix_loaded = {}
        self._fix_outdated = set()
        self._fix_exposed = set()
        self._fix_judged = {}
        self._fix_retire_page = False
        self._fix_unread = None
        self._fix_stopped = False
        self._fix_force_recreate = set()
        self._operator_choices = {}
        self._skipped_questions = []
        self._written_secrets = {}
        self._orphan_containers = []
        self._agent_temp_services = []

        # Before the diagnosis, so the checks below report the state the
        # operator asked for rather than the one they are leaving.
        switched: List[Dict[str, Any]] = []
        requested = self._requested_channel(args)
        if requested:
            switched = self._switch_channel(args, requested)

        results = self._diagnose(args)

        before = {result.get("name"): result.get("level") for result in results}
        owner = self._note_stack_files_owner(results)
        # The secrets come with the deploy too, so no answer is asked for where it could not last.
        if args.fix and owner != stack_files.REPOSITORY and guidance.interactive(args, resident=self._resident_apply(args)):
            self._ask_operator_questions(results)
        fixed = switched + (self._maybe_fix(args, results) if args.fix else [])
        if args.fix:
            # After the other repairs: hardening re-renders the block on its tag.
            try:
                pinned = self._fix_composer_pin(args)
            except OSError as exc:
                self._fix_stopped, pinned = True, [_stopped(exc)]
            if pinned:
                fixed.extend(pinned)
                index = next((i for i, r in enumerate(results) if r["name"] == "composer-channel"), None)
                if index is not None:
                    results[index] = self._check_composer_channel()
            if self._fix_stopped:
                fixed.extend(self._report_unfinished(self._fix_baseline))
            elif self._fix_confirmed:
                fixed.extend(self._finish_fix(args, self._fix_baseline))
                # Last: whatever this run itself left root-owned in Composer's own folders
                # (an app-permissions walk's manifest, a helper container's archive).
                swept = stack_owner.root_owned(".", extra=self._maintenance_compose_files()) if stack_owner.can_heal() else []
                if swept:
                    fixed.append(self._heal_stack_owners(swept))
        if args.fix and any(entry["level"] == OK and entry["name"].startswith("fix:") for entry in fixed):
            # The fixes may have added or removed services.
            self.discover_services(silent=True)
        if args.fix:
            self._recheck_after_fix(results)
            self._settle_stored_files(results)
        if owner == stack_files.REPOSITORY:
            stack_files.redirect(results)
        if args.fix:
            declined = any(
                entry.get("level") == WARN and str(entry.get("message", "")).endswith("declined.") for entry in fixed
            )
            self._fix_summary = guidance.summary(
                results, fixed, self._skipped_questions, before=before, declined=declined,
            )

        return results, fixed

    def run_checkup(self, args) -> int:
        if getattr(args, "files", None) is not None:
            from .. import file_check

            if args.fix or args.deep or args.beta or args.stable:
                print("✖ check --files only reads files; run --fix, --deep, --beta and --stable without it.", file=sys.stderr)
                return 2
            results, fixed = file_check.inspect(args.files, args.dlux), []
        else:
            try:
                results, fixed = self.collect_checkup(args)
            except OSError as exc:
                where = f" ({exc.filename})" if exc.filename else ""
                results, fixed = [_result(FAIL, "check", f"The check could not finish: {exc.strerror or exc}{where}.")], []

        if args.json:
            import json

            print(json.dumps({"results": results, "fixes": fixed}, indent=2))
        else:
            self._print_checkup(results, fixed)
            if getattr(args, "fix", False):
                guidance.print_summary(getattr(self, "_fix_summary", None))

        if getattr(args, "fix", False) and getattr(args, "resident_apply", False):
            for reason in repair_trouble(results, fixed)[:1]:
                # The last marked line is what the executor hands to the card.
                print(f"✖ {' '.join(reason.split())}")
            return panel_exit(results, fixed)
        return 1 if any(r["level"] == FAIL for r in results + fixed) else 0

    @staticmethod
    def _print_checkup(results: List[Dict[str, Any]], fixes: List[Dict[str, Any]]):
        print("composer check\n")
        for r in results:
            print(f" {_ICONS[r['level']]} {r['name']}: {r['message']}")
            if r.get("fix") and r["level"] != OK:
                print(f"     ↳ {r['fix']}")
        for f in fixes:
            print(f" {_ICONS[f['level']]} {f['name']}: {f['message']}")
        fails = sum(1 for r in results if r["level"] == FAIL)
        warns = sum(1 for r in results if r["level"] == WARN)
        failed = sum(1 for f in fixes if f["level"] == FAIL)
        print("")
        if fails or failed:
            print(f"✖ {fails} problem(s), {warns} warning(s)." + (f" {failed} repair(s) failed." if failed else ""))
        elif warns:
            print(f"⚠ {warns} warning(s); no blocking problems.")
        else:
            print("✔ All checks passed.")
