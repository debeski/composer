"""`dlux update`, its dry run, and `dlux rollback`: run the operation, publish the result and choose the exit code."""

from __future__ import annotations

import sys
import traceback

from ..dlux_package_update import apply_package_update, PackageUpdateResult, rollback_package_update
from ..dlux_runtime import DluxRuntime
from ..package_report import PackageReport
from . import availability, image_version
from .availability import _resolved_channel, run_availability_check
from .stack_access import _active_files, _without_the_runtime_volume
from .stack_operations import _build_operations, _pre_update_backup, _restart_problem, _restart_services


def _staged_source(args, runtime):
    """The release source for `--staged-wheel`, or None for the network one.

    The executor applies releases this way: it holds the Docker authority but no
    egress, so the agent fetches and verifies the wheel and hands over only what
    it must hash to. See composer/dlux_package_stage.py.
    """
    if not args.staged_wheel:
        if args.staged_sha256:
            raise ValueError("--staged-sha256 means nothing without --staged-wheel.")
        return None
    if args.mode != "apply":
        raise ValueError("--staged-wheel applies a release; it cannot be rolled back.")
    if not args.staged_sha256 or not args.version:
        raise ValueError("--staged-wheel requires --staged-sha256 and --version.")
    from ..dlux_package_stage import StagedRelease

    return StagedRelease(
        runtime, filename=args.staged_wheel, sha256=args.staged_sha256, version=args.version,
    )


def _say(message) -> None:
    print(f"⟳ {message}", flush=True)


def _dry_run(args, runtime, staged) -> int:
    """Resolve and verify what `dlux update` would apply, activating nothing.

    It holds the update lock too: a staged wheel unpacks into the volume's
    ``staging/``, where a running update keeps the release it is about to stage.
    """
    from .. import dlux_release_source
    from ..dlux_package_update import _discard, quarantine_message

    source = staged or dlux_release_source
    extra = {"say": _say} if source is dlux_release_source else {}
    if source is dlux_release_source and not args.version:
        extra["exclude"] = runtime.quarantined_versions()
        extra["installed"] = availability._installed_or_problem(runtime)[0]
    try:
        with runtime.package_operation_lock():
            candidate, unpacked = source.obtain(
                args.version, channel=_resolved_channel(runtime), **extra,
            )
            _discard(unpacked)
    except Exception as exc:
        print(f"✖ {availability.stack_schema_way_out(str(exc), runtime, baked=image_version._baked_version_probe(args), compose_files=_active_files(args)) or exc}",
              file=sys.stderr)
        return 1
    held = "" if args.retry_quarantined else quarantine_message(runtime, candidate.version)
    if held:
        print(f"✖ {held}", file=sys.stderr)
        return 1
    print(f"✔ {candidate.version} resolved and verified (dry run; nothing activated).")
    return 0


def run_dlux_update(args, argv=None) -> int:
    runtime = DluxRuntime(args.runtime_root)
    if not runtime.exists():
        return _without_the_runtime_volume(args, argv)

    if args.check:
        return run_availability_check(args, runtime)

    services, explicit = _restart_services(args)

    try:
        if args.retry_quarantined and not args.version:
            raise ValueError("--retry-quarantined requires --version: name the release to retry.")
        staged = _staged_source(args, runtime)
    except ValueError as exc:
        print(f"✖ {exc}", file=sys.stderr)
        return 2

    if args.dry_run:
        return _dry_run(args, runtime, staged)

    restart, health_check = _build_operations(args, services, only_defined=not explicit)
    report = PackageReport(args.status_file, mode=args.mode)

    def progress(message):
        _say(message)
        if " " in message:  # A step without a message says only its name.
            report.note(message)

    def waiting(message):
        _say(message)
        report.waiting(message)

    before_swap = _pre_update_backup(args)
    restart_problem = _restart_problem(args, services)

    try:
        if args.mode == "rollback":
            result = rollback_package_update(
                runtime, restart=restart, health_check=health_check, progress=progress,
                before_swap=before_swap, restart_problem=restart_problem, baked_version=image_version._baked_version_probe(args),
                target_version=args.version, force=args.force, on_step=report.step,
            )
        else:
            result = apply_package_update(
                runtime, restart=restart, health_check=health_check,
                target_version=args.version, progress=progress, before_swap=before_swap,
                restart_problem=restart_problem,
                retry_quarantined=args.retry_quarantined, baked_version=image_version._baked_version_probe(args),
                on_step=report.step, on_wait=waiting,
                **({"source": staged} if staged else {}),
            )
    except Exception as exc:  # Whoever started it from the panel sees no traceback here.
        result = PackageUpdateResult(
            ok=False, critical=report.swapped, detail=traceback.format_exc(),
            message=f"Composer stopped {report.where()}: {type(exc).__name__}: {exc}",
        )

    if not result.ok and not result.critical:
        # The report is what DjangoLux shows for a panel-started update.
        result.message = availability.stack_schema_way_out(
            result.message, runtime, baked=image_version._baked_version_probe(args), compose_files=_active_files(args),
        ) or result.message
    report.finish(result)

    if result.detail:
        print(f"\n{result.detail}\n", file=sys.stderr)
    if result.ok:
        print(f"✔ {result.message}", flush=True)
        return 0
    if result.critical:
        # Distinct exit code: the deployment needs a human, and a caller that
        # retries on failure must not retry this.
        print(f"✖ CRITICAL: {result.message}", file=sys.stderr)
        return 3
    print(f"✖ {result.message}", file=sys.stderr)
    return 1
