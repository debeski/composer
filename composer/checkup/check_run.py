"""One run of check: the lock, every finding in its order, the repairs, the report and the exit code."""

import copy
import stat
import sys
import time
from pathlib import Path
from typing import Any, Dict, List, Tuple

from .. import check_lock, guidance, stack_files, stack_owner
from ..secrets_manager import PLAINTEXT_ENV_CANDIDATES
from .findings import _ICONS, _result, _stopped, FAIL, OK, WARN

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

        ``--fix`` runs one at a time per project (``check_lock``): a second one
        is refused before it reads anything, and a run that was killed is
        reported by the next.
        """
        self._fix_summary = None
        if not getattr(args, "fix", False):
            return self._collect_checkup(args)
        try:
            with check_lock.hold(".") as interrupted:
                leftovers = self._clear_leftovers(everything=bool(interrupted))
                results, fixed = self._collect_checkup(args)
        except check_lock.CheckFixLockError as exc:
            return [_result(FAIL, "check-fix", str(exc))], []
        except OSError as exc:
            reading = copy.copy(args)
            reading.fix = reading.beta = reading.stable = False
            return self._collect_checkup(reading)[0], [_stopped(exc)]
        fixed[:0] = leftovers
        if interrupted:
            fixed.insert(0, _result(
                WARN,
                "check-fix",
                f"The previous 'check --fix' ({check_lock.describe(interrupted)}) was stopped before it "
                "finished, so one of its fixes may have stopped halfway. This run checked everything again; "
                "the originals of what each fix changed are under .xclude/composer-check/.",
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
        self._fix_recreated = set()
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

        results: List[Dict[str, Any]] = []
        results.extend(self._check_docker())
        results.append(self._check_compose_files())
        encoding = self._check_file_encoding()
        if encoding is not None:
            results.append(encoding)
        results.append(self._check_compose_parses())
        project_name = self._check_project_name()
        if project_name is not None:
            results.append(project_name)
        results.append(self._check_secrets())
        quotes = self._check_secret_quotes()
        if quotes is not None:
            results.append(quotes)
        results.extend(self._check_wrappers())
        owners = self._check_stack_owners()
        if owners is not None:
            results.append(owners)
        results.append(self._check_composer_channel())
        if self.services:
            results.append(self._check_required_vars())
            results.append(self._check_topology())
            resident = self._check_resident_commands()
            if resident is not None:
                results.append(resident)
            proxy = self._check_docker_proxy()
            if proxy is not None:
                results.append(proxy)
            results.append(self._check_removed_services())
            orphans = self._check_orphan_containers()
            if orphans is not None:
                results.append(orphans)
            leftovers = self._check_agent_temp()
            if leftovers is not None:
                results.append(leftovers)
            results.append(self._check_dlux_updater_executor())
            results.append(self._check_proxy_routes())
            results.append(self._check_stack_schema())
            endings = self._check_line_endings()
            if endings is not None:
                results.append(endings)
            proxy_files = self._check_proxy_config()
            if proxy_files is not None:
                results.append(proxy_files)
            results.append(self._check_maintenance_page())
            results.append(self._check_media_privacy())
            sending = self._check_send_files()
            if sending is not None:
                results.append(sending)
            results.append(self._check_fetch_metadata())
            https = self._check_https()
            if https is not None:
                results.append(https)
            results.append(self._check_front_proxy())
            results.append(self._check_relay_env())
            relay_version = self._check_relay_version()
            if relay_version is not None:
                results.append(relay_version)
            registry_check = self._check_registry_login()
            if registry_check is not None:
                results.append(registry_check)
            results.append(self._check_update_policy())
            for credential in (
                self._check_dlux_key(), self._check_signin_env(),
                self._check_admin_pass(), self._check_admin_pass_default(), self._check_postgres_password()
            ):
                if credential is not None:
                    results.append(credential)
            redis = self._check_redis_persistence()
            if redis is not None:
                results.append(redis)
            permissions = self._check_app_permissions(deep=bool(args.deep or args.fix))
            if permissions is not None:
                results.append(permissions)
            worker = self._check_task_worker()
            if worker is not None:
                results.append(worker)
            floor = self._check_image_floor()
            if floor is not None:
                results.append(floor)
            django = self._check_django_advisories()
            if django is not None:
                results.append(django)
            drift = self._check_scaffold_drift()
            if drift is not None:
                results.append(drift)
            celery = self._check_celery()
            if celery is not None:
                results.append(celery)
            states = self._check_service_states()
            if states is not None:
                results.append(states)
            corrupt = self._check_redis_aof()
            if corrupt is not None:
                results.append(corrupt)
            pending = self._check_pending_recreate()
            if pending is not None:
                results.append(pending)
            results.append(self._check_versions())
            if args.deep:
                results.append(self._run_deep(args.deep_service, args.deep_command))

        before = {result.get("name"): result.get("level") for result in results}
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
        # The secrets come with the deploy too, so no answer is asked for where it could not last.
        if args.fix and owner != stack_files.REPOSITORY and guidance.interactive(args, resident=self._resident_apply(args)):
            self._ask_operator_questions(results)
        fixed = switched + (self._maybe_fix(args, results) if args.fix else [])
        if args.fix:
            # After the other repairs: hardening re-renders the block on its tag.
            pinned = self._fix_composer_pin(args)
            if pinned:
                fixed.extend(pinned)
                index = next((i for i, r in enumerate(results) if r["name"] == "composer-channel"), None)
                if index is not None:
                    results[index] = self._check_composer_channel()
            if self._fix_confirmed:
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
        print("")
        if fails:
            print(f"✖ {fails} problem(s), {warns} warning(s).")
        elif warns:
            print(f"⚠ {warns} warning(s); no blocking problems.")
        else:
            print("✔ All checks passed.")
