"""`composer dlux` — check, apply, or roll back an inline DjangoLux release.

The plumbing between the trigger file / agent command and the orchestration in
``dlux_package_update``. This is where the injected `restart` and `health_check`
become real Docker work: a scoped `docker compose restart` of the services that
run DjangoLux, followed by the same health wait `composer update` uses.

`dlux-updater` is deliberately *not* restarted here. It is the service being
retired (removed in DjangoLux v1.9.0), it is labelled
``org.dlux.restart: "protected"``, and restarting it mid-update is exactly the
loop this design removes.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import traceback
from typing import Tuple
from pathlib import Path

from . import safe_files
from .dlux_package_update import PackageUpdateResult, apply_package_update, rollback_package_update
from .dlux_runtime import DluxRuntime, DluxRuntimeError
from .package_report import PackageReport
from .service_selection import parse_service_list
from .volume_files import volume_folder

DEFAULT_RUNTIME_ROOT = "/opt/dlux-runtime"
# Services that load DjangoLux from the runtime volume and must pick up a new
# release, restarted where the stack defines them: `worker` from stack schema 5,
# `celery` before it and, for project tasks, alongside it. `dlux-updater` is
# excluded on purpose (see the module docstring).
DEFAULT_RESTART_SERVICES = ("web", "worker", "celery")


def parse_dlux_update_args(argv, *, action="update"):
    if action not in {"check", "update", "rollback"}:
        raise ValueError(f"unsupported dlux action: {action}")
    parser = argparse.ArgumentParser(
        prog=f"composer dlux {action}",
        description="Check, apply, or roll back an inline DjangoLux release on the runtime volume.",
    )
    parser.add_argument(
        "--version", default="",
        help=("Target version (default: the newest eligible release; for rollback, the newest "
              "staged release below the active one)"),
    )
    parser.add_argument(
        "--runtime-root",
        default=os.environ.get("DLUX_UPDATE_RUNTIME_ROOT", DEFAULT_RUNTIME_ROOT),
        help="DjangoLux runtime volume root",
    )
    parser.add_argument("-f", "--file", help="Alternate compose file")
    parser.add_argument("-d", "--dev", action="store_true", help="Use compose.dev.yml")
    parser.add_argument("--status-file", help="Write the result as JSON to PATH")
    if action == "check":
        parser.add_argument(
            "--availability-file", default=None,
            help="Where the check writes its result (default: state/package-available.json)",
        )
    else:
        parser.set_defaults(availability_file=None)
        parser.add_argument(
            "--restart-service", action="append", dest="restart_services", default=None,
            metavar="SERVICE", help="Service to restart (repeatable; default: web, worker and celery, where defined)",
        )
    if action in {"update", "rollback"}:
        parser.add_argument(
            "--backup", choices=("data", "full", "skip"),
            default=os.environ.get("COMPOSER_DLUX_BACKUP", "data").strip().lower() or "data",
            help=(
                "Pre-update DjangoLux backup the CLI takes in the stack before swapping: "
                "data (default; database), full (database and media) or skip. Not taken "
                "when DjangoLux handed the update over, because it backed up first."
            ),
        )
    else:
        parser.set_defaults(backup="skip")
    if action == "update":
        parser.add_argument(
            "--dry-run", action="store_true",
            help="Resolve and verify the release, but do not activate or restart it",
        )
        parser.add_argument(
            "--staged-wheel", default="", metavar="FILENAME",
            help="Apply a wheel already staged in the runtime volume's downloads/ (no network)",
        )
        parser.add_argument(
            "--staged-sha256", default="", metavar="HEX",
            help="The digest --staged-wheel must hash to; required with it",
        )
        parser.add_argument(
            "--retry-quarantined", action="store_true",
            help=(
                "Apply the --version an earlier failed update quarantined on this deployment "
                "(refused otherwise); a healthy retry clears the quarantine"
            ),
        )
    else:
        parser.set_defaults(dry_run=False, staged_wheel="", staged_sha256="", retry_quarantined=False)
    if action == "rollback":
        parser.add_argument(
            "--force", action="store_true",
            help=("Roll back although a staged release in between declares that older code "
                  "cannot run on its database schema (restore a pre-update backup first)"),
        )
    else:
        parser.set_defaults(force=False)
    parser.add_argument(
        # Set on the child composer this command starts when the runtime volume
        # is not mounted where it runs. Not for hand use: it turns the missing
        # volume back into the plain failure it is inside that container.
        "--no-delegate", action="store_true", help=argparse.SUPPRESS,
    )
    args = parser.parse_args(argv)
    args.action = action
    args.mode = "rollback" if action == "rollback" else "apply"
    args.check = action == "check"
    return args


AVAILABILITY_FILENAME = "package-available.json"


def stack_schema_way_out(message: str, runtime, *, channel=None, baked=None, memory=None, compose_files=None) -> str:
    """A stack schema refusal (``message``) rewritten to name the real way out, or ``""``.

    The release source refuses a release whose stack schema floor the stack is
    below and says to run ``check --fix``; on an old stack ``check --fix`` in
    turn needs a newer DjangoLux. This names what breaks the circle, worked out
    from the release data: the newest release the stack still takes inline,
    then ``check --fix``, then a project image for what no inline release
    reaches (break-it finding #1). ``baked`` (``() -> str``) reads the DjangoLux
    the project image bakes, so no release it is too old for is named; without
    it no release is held back for its image floor. ``compose_files``: the
    active ones, where they are not the default.
    """
    from . import dlux_upgrade_path as path
    from . import media_migration

    refusal = path.parse_refusal(message)
    if refusal is None:
        return ""
    try:
        by_hand = media_migration.by_hand_reason(media_migration.inspect(Path("."), compose_files))
    except (OSError, ValueError):
        by_hand = ""
    try:
        running, _verified = installed_release(runtime.read_active() if runtime.exists() else {})
    except Exception:
        running = ""
    if channel is None:
        channel = _resolved_channel(runtime)
    try:
        exclude = runtime.quarantined_versions()
    except Exception:
        exclude = []
    try:
        baked_version = baked() if baked else ""
    except Exception:
        baked_version = ""
    found = path.find_stone(
        running, below=refusal["version"], channel=channel, exclude=exclude, baked=baked_version,
        memory=memory,
    )
    return refusal["summary"] + " " + path.update_way_out(
        refused=refusal["version"], needed=refusal["floor"], stamp=refusal["stamp"],
        running=running, by_hand=by_hand, **found._asdict(),
    )


def write_availability(runtime, payload, path=None) -> Path:
    """Publish availability where DjangoLux reads it, atomically."""
    target = Path(path) if path else (runtime.state_dir / AVAILABILITY_FILENAME)
    if path:
        target.parent.mkdir(parents=True, exist_ok=True)
    else:
        volume_folder(target.parent)
    # The state directory is a shared volume: never follow a planted temp-file symlink.
    return safe_files.atomic_write_json(target, payload)


def release_display(manifest) -> dict:
    """The offered release's own notes, for DjangoLux's review dialog.

    Only the display fields leave the verified wheel's manifest. DjangoLux bounds
    them again and keeps the link only when it is that release's own page.
    """
    if not isinstance(manifest, dict):
        return {}
    source = manifest.get("display") if isinstance(manifest.get("display"), dict) else manifest
    display = {key: source[key] for key in ("summary", "release_url") if isinstance(source.get(key), str)}
    highlights = source.get("highlights")
    if isinstance(highlights, list):
        display["highlights"] = [item for item in highlights if isinstance(item, str)]
    return display


def build_availability_payload(target_version="", *, channel=None, runtime=None, state_dir=None,
                               baked=None, memory=None, compose_files=None) -> dict:
    """Resolve and verify the newest release, as a publishable report.

    A failure becomes a report too, never an exception: DjangoLux showing "could
    not check" is correct, and far better than it showing a stale "up to date"
    after PyPI became unreachable or an attestation stopped verifying.

    Without an explicit ``channel`` the deployment's published policy decides,
    read from ``runtime`` or ``state_dir``; with neither it is stable.
    ``baked`` (``() -> str``) reads the DjangoLux the project image bakes, for the
    stack schema advice (``stack_schema_way_out``); it runs only on a refusal.
    ``compose_files`` are for it too.
    ``memory`` (a ``WheelMemory``) spares an unchanged release its download.
    """
    from . import dlux_channel
    from . import dlux_release_source as source
    from .dlux_package_update import quarantine_message

    policy_error = ""
    if channel is None:
        if runtime is not None:
            state_dir = runtime.state_dir
        if state_dir is None:
            channel = dlux_channel.STABLE
        else:
            channel, policy_error = dlux_channel.read_policy(state_dir)
    if runtime is None and state_dir is not None:
        # state/ sits in the runtime root, beside failed/.
        runtime = DluxRuntime(Path(state_dir).parent)
    # Releases an update rolled back here: never offered as the newest release,
    # or DjangoLux's Updates card would keep offering what already failed.
    quarantined = runtime.quarantined_versions() if runtime is not None else []
    try:
        described = source.describe(
            target_version, channel=channel, exclude=() if target_version else quarantined,
            memory=memory,
        )
    except Exception as exc:
        payload = {
            "checked_at": _utc_now(),
            "available": False,
            "version": "",
            "inline_safe": False,
            "channel": channel,
            "reason": "",
            # A policy that could not be read is reported alongside the real
            # failure rather than instead of it: the operator needs to know the
            # check ran on stable because the policy was unreadable, not just
            # that it found nothing.
            "error": " ".join(part for part in (str(exc), policy_error) if part),
            "quarantined": quarantined,
        }
        # DjangoLux 1.17.1 and later word a known refusal from these and drop
        # it once it no longer holds; older releases read only `error`.
        code = getattr(exc, "code", "")
        params = getattr(exc, "params", None)
        if code and isinstance(params, dict):
            payload["error_code"] = code
            payload["error_params"] = dict(params)
        return payload
    inline_safe, reason = described["inline_safe"], described["reason"]
    if not inline_safe and runtime is not None:
        reason = stack_schema_way_out(reason, runtime, channel=channel, baked=baked, memory=memory, compose_files=compose_files) or reason
    # Only a pinned check can land on one.
    held = quarantine_message(runtime, described["version"]) if runtime is not None else ""
    if held:
        inline_safe, reason = False, held
    return {
        "checked_at": _utc_now(),
        "available": True,
        "version": described["version"],
        "inline_safe": inline_safe,
        "channel": described.get("channel", channel),
        "prerelease": bool(described.get("prerelease")),
        "reason": reason,
        "display": release_display(described.get("manifest")),
        "error": policy_error,
        "quarantined": quarantined,
    }


def installed_release(active) -> Tuple[str, bool]:
    """``(version, verified)`` for the active release.

    A volume release is the version on disk. An image activation's ``version``
    is only what DjangoLux last recorded: after the image moves to an older
    DjangoLux it can name a release that is not running, and from the runtime
    volume Composer cannot read the baked package to check.
    """
    if not isinstance(active, dict):
        return "", False
    return str(active.get("version") or ""), active.get("source") == "volume"


def availability_summary(payload: dict, installed: str = "", verified: bool = True) -> str:
    """One line for a successful check, relative to what is installed.

    The payload names the newest release on the channel, which is not an update
    when the deployment already runs it or something newer (a beta, after an
    opt-out). DjangoLux makes the same comparison before offering anything.
    """
    from . import versions

    latest = str(payload.get("version") or "")
    channel = payload.get("channel") or ""
    if latest and latest in (payload.get("quarantined") or ()):
        return str(payload.get("reason") or f"DjangoLux {latest} is quarantined on this deployment")
    current, candidate = versions.try_parse(installed), versions.try_parse(latest)
    if current is not None and candidate is not None and candidate <= current:
        where = f" on the {channel} channel" if channel else ""
        if not verified:
            return (
                f"DjangoLux {latest} is the newest release{where}; the image's DjangoLux is recorded as "
                f"{installed}, which Composer cannot verify (the Updates card compares with what is running)"
            )
        if candidate == current:
            return f"Up to date: DjangoLux {installed} is the newest release{where}"
        return f"Up to date: DjangoLux {installed} is newer than {latest}, the newest release{where}"
    state = "inline-safe" if payload.get("inline_safe") else "requires an image rebuild"
    channel_note = f", {channel} channel" if channel else ""
    return f"DjangoLux {latest} available ({state}{channel_note})"


def run_availability_check(args, runtime) -> int:
    """`composer dlux check`: resolve, verify and publish. Never activates anything."""
    baked = _once(_baked_version_probe(args))
    payload = build_availability_payload(args.version, runtime=runtime, baked=baked, compose_files=_active_files(args))
    path = write_availability(runtime, payload, args.availability_file)
    if not payload.get("available"):
        print(f"✖ {payload['error']}", file=sys.stderr)
        print(f"  published to {path}", file=sys.stderr)
        return 1
    installed, verified, pointer_problem = _installed_or_problem(runtime)
    if not installed:
        # No usable pointer: the baked package is what runs, so compare with it
        # and never offer an older release as an update.
        installed = baked()
        verified = bool(installed)
    print(f"✔ {availability_summary(payload, installed, verified)} — published to {path}")
    if not payload.get("inline_safe") and payload.get("reason"):
        print(f"  ↳ {payload['reason']}")
    if payload.get("error"):
        print(f"  note: {payload['error']}", file=sys.stderr)
    skipped = [version for version in payload.get("quarantined") or () if version != payload.get("version")]
    if skipped and not args.version:
        print(
            f"  note: not offered, quarantined after a failed update here: {', '.join(skipped)} "
            "(retry one with 'dlux update --version V --retry-quarantined')",
            file=sys.stderr,
        )
    if pointer_problem:
        print(f"✖ {pointer_problem}", file=sys.stderr)
        return 1
    return 0


def _installed_or_problem(runtime):
    """``(version, verified, problem)``: what is installed, or why the pointer is unusable."""
    if not runtime.exists():
        return "", False, ""
    try:
        version, verified = installed_release(runtime.read_active())
    except DluxRuntimeError as exc:
        return "", False, str(exc)
    return version, verified, ""


def _resolved_channel(runtime) -> str:
    """The published channel for this deployment, or stable when unreadable."""
    from . import dlux_channel

    channel, _error = dlux_channel.read_policy(runtime.state_dir)
    return channel


def _utc_now() -> str:
    from datetime import datetime, timezone as _tz

    return datetime.now(_tz.utc).isoformat()


def _restart_services(args):
    """``(services, explicit)``: the operator's list, else the defaults."""
    if args.restart_services:
        return list(args.restart_services), True
    configured = parse_service_list(os.environ.get("COMPOSER_DLUX_RESTART_SERVICES", ""))
    if configured:
        return configured, True
    return list(DEFAULT_RESTART_SERVICES), False


def restarts_on_generation(service) -> bool:
    """Does this compose service run DjangoLux's supervisor with its generation watch?"""
    if not isinstance(service, dict):
        return False
    parts = []
    for key in ("entrypoint", "command"):
        value = service.get(key)
        if isinstance(value, str):
            parts.append(value)
        elif isinstance(value, list):
            parts.extend(str(item) for item in value)
    text = " ".join(parts)
    return "dlux.updater.supervisor" in text and "--no-watch" not in text


def _build_operations(args, services, *, only_defined=False):
    """Return `(restart, health_check)` bound to a configured launcher.

    ``only_defined`` drops the services the stack does not define, so the
    defaults fit a stack with `worker`, `celery` or both.
    """
    from .launcher import DockerComposeLauncher

    launcher = DockerComposeLauncher()
    launcher.compose_file = args.file
    launcher.dev_mode = args.dev
    launcher.resolve_active_compose_files()
    # A recreated container is built from the interpolated compose config, so it
    # needs the deployment's secrets — a restart reuses the existing container
    # and never did. Without them the new container would come up on compose
    # defaults and a placeholder SECRET_KEY; refuse instead (see restart()).
    secrets_ok, secrets_error = launcher.resolve_secrets()
    # They come before the config: `${VAR:?}` makes it unreadable without them.
    config = launcher.compose_config_json() or {}
    defined = config.get("services") if isinstance(config, dict) else None
    if not isinstance(defined, dict):
        defined = {}
    if only_defined and defined:
        services = [name for name in services if name in defined]
    self_restarting = {
        name for name in services if name != "web" and restarts_on_generation(defined.get(name))
    }
    launcher.restart_mode = True
    launcher.restart_service = None
    launcher.restart_services = list(services)

    def restart():
        # The service whose pre_start applies migrations must be RECREATED, not
        # restarted: Compose runs lifecycle hooks on create only, so a restart
        # activates a release whose migrations nobody applies — web and the
        # worker then wait for them for ever and the health gate rolls the
        # update back. Every other service is restarted as before.
        appliers = [name for name in launcher.migration_applier_services() if name in services]
        if appliers and not secrets_ok:
            return False, (
                f"Refusing to recreate {', '.join(appliers)} without the deployment's "
                f"secrets: {secrets_error} The release was not activated."
            )
        ok, out, err = launcher.recreate_containers(appliers)
        if not ok:
            return False, launcher.start_failure(out, err)
        # A task service under the watching supervisor restarts itself when the
        # activation bumps the generation; a second restart from here stopped it
        # again mid-task. web is still restarted: the health gate reads a fresh
        # container.
        rest = [name for name in services if name not in appliers and name not in self_restarting]
        if not rest:
            return True, ""
        launcher.restart_services = list(rest)
        ok, out, err = launcher.restart_containers()
        launcher.restart_services = list(services)
        return ok, "" if ok else launcher.start_failure(out, err)

    def health_check():
        # Scope the health wait to the services actually restarted, so an
        # unrelated unhealthy service does not veto a good update.
        launcher.services = list(services)
        return launcher.monitor_health()

    return restart, health_check


def _restart_problem(args, services):
    """``() -> str``: why the restart after the swap could not work, or ''.

    A service that applies migrations is recreated, which needs the secrets, and
    Compose files that cannot be read do not say which service that is. Noticed
    after the swap, a release with nothing wrong would be rolled back and quarantined.
    """

    def problem():
        launcher = _launcher_for(args)
        secrets_ok, secrets_error = launcher.resolve_secrets()
        if secrets_ok:
            return ""
        appliers = [name for name in launcher.migration_applier_services() if name in services]
        if appliers:
            return f"{', '.join(appliers)} cannot be recreated without the deployment's secrets: {secrets_error}"
        if launcher.compose_config_json() is None:
            return f"the Compose files cannot be read without the deployment's secrets: {secrets_error}"
        return ""

    return problem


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
    from .dlux_package_stage import StagedRelease

    return StagedRelease(
        runtime, filename=args.staged_wheel, sha256=args.staged_sha256, version=args.version,
    )


def _without_the_runtime_volume(args, argv) -> int:
    """The runtime root is a container path; find it and re-run there.

    The deployer CLI runs in a container (or on a host) with no runtime mount,
    which is not an error — it is the normal way an operator types this command.
    See composer/dlux_runtime_access.py for why the work goes to a sibling
    container rather than to a service of the stack.
    """
    if args.no_delegate:
        print(f"✖ No DjangoLux runtime volume at {args.runtime_root}.", file=sys.stderr)
        return 2
    from .dlux_runtime_access import RuntimeVolumeError, delegate_dlux_update

    try:
        return delegate_dlux_update(args, list(argv or []))
    except RuntimeVolumeError as exc:
        print(f"✖ {exc}", file=sys.stderr)
        return 2


def _pre_update_backup(args):
    """The snapshot to take before the swap, or None.

    None when the operator chose `--backup skip`, and when the executor runs
    this on DjangoLux's behalf (`COMPOSER_OPERATION_ID` is set): DjangoLux took
    the backup itself before handing the update over, and a second one would
    only double the wait.
    """
    if args.backup == "skip" or os.environ.get("COMPOSER_OPERATION_ID"):
        return None
    from .dlux_snapshot import take_snapshot
    from .launcher import DockerComposeLauncher

    def snapshot():
        launcher = DockerComposeLauncher()
        launcher.compose_file = args.file
        launcher.dev_mode = args.dev
        launcher.resolve_active_compose_files()
        launcher.resolve_secrets()
        ok, detail = take_snapshot(launcher, args.backup)
        if not ok:
            detail += " Pass --backup skip to update without one."
        return ok, detail

    return snapshot


# How DjangoLux's supervisor names the baked release: `DLUX_BAKED_VERSION`, else
# the image package's own version (`dlux.updater.supervisor.runtime_environment`).
BAKED_VERSION_SCRIPT = (
    "import os, dlux; print(os.environ.get('DLUX_BAKED_VERSION') or dlux.__version__)"
)


def _launcher_for(args):
    """A launcher on the Compose files ``args`` asks for (``-f``, ``-d``)."""
    from .launcher import DockerComposeLauncher

    launcher = DockerComposeLauncher()
    launcher.compose_file = args.file
    launcher.dev_mode = args.dev
    launcher.resolve_active_compose_files()
    return launcher


def _active_files(args) -> list:
    return list(_launcher_for(args).active_compose_files)


def _baked_version_probe(args):
    """``() -> str`` for the rollback: the DjangoLux baked into the project image.

    The runtime volume cannot answer this: it records the baked version only
    while the image copy is in force. A fresh `web` container started with
    `run --no-deps` and a plain `python` entrypoint has no supervisor, so no
    volume release on its path; it works while web is down and never starts db
    or redis. Any failure reads as ``''`` (unknown), never as an error.
    """

    def probe() -> str:
        from .versions import try_parse

        try:
            launcher = _launcher_for(args)
            launcher.resolve_secrets()
            ok, out, _err = launcher.run_docker_compose(
                ["run", "--rm", "--no-deps", "--entrypoint", "python", "-T",
                 "web", "-c", BAKED_VERSION_SCRIPT],
                timeout=60,
            )
        except Exception:
            return ""
        lines = [line.strip() for line in str(out or "").splitlines() if line.strip()]
        if not ok or not lines or try_parse(lines[-1]) is None:
            return ""
        return lines[-1]

    return probe


def _once(probe):
    """``probe``, run at most once: one check needs the baked version in two places."""
    memo = []

    def once() -> str:
        if not memo:
            memo.append(probe())
        return memo[0]

    return once


def _baked_from_output(out) -> str:
    from .versions import try_parse

    lines = [line.strip() for line in str(out or "").splitlines() if line.strip()]
    return lines[-1] if lines and try_parse(lines[-1]) is not None else ""


def read_baked_dlux(image: str) -> str:
    """The DjangoLux the local ``image`` bakes, or ``''``; never raises.

    ``BAKED_VERSION_SCRIPT`` in a throwaway container of the image, as `check`
    reads it (no network, no mounts, nothing pulled). Where Docker refuses to
    run one (the agent's read-only socket proxy), the image's baked-version
    label (``downgrade_guard.label_versions``) answers instead.
    """
    import subprocess

    from .downgrade_guard import label_versions

    image = str(image or "").strip()
    if not image:
        return ""

    def docker(argv, timeout):
        try:
            proc = subprocess.run(["docker", *argv], capture_output=True, text=True, timeout=timeout)
        except (OSError, subprocess.SubprocessError):
            return None
        return proc.stdout if proc.returncode == 0 else None

    baked = _baked_from_output(docker(
        ["run", "--rm", "--pull", "never", "--network", "none", "--cap-drop", "ALL",
         "--security-opt", "no-new-privileges:true", "--entrypoint", "python", image,
         "-c", BAKED_VERSION_SCRIPT],
        60,
    ))
    if baked:
        return baked
    out = docker(["image", "inspect", image, "--format", "{{json .Config.Labels}}"], 20)
    try:
        labels = json.loads((out or "").strip() or "null")
    except ValueError:
        labels = None
    return label_versions(labels).get("dlux", "") if isinstance(labels, dict) else ""


def resident_baked_probe(image: str = ""):
    """``() -> str`` for the resident agent's availability check (the Operations panel).

    It has no CLI arguments to start a ``web`` container from: it reads the
    project image the resident block names (``WEB_IMAGE``, else the Compose
    file's watched images). In an executor deployment the agent has no Docker
    API, so the executor reads it (``image_baked_dlux``). Any failure, an older
    executor included, reads as ``''`` (unknown), never as an error.
    """

    def probe() -> str:
        try:
            from . import executor_client
            from .watcher import _compose_check_images

            target = image or str(os.environ.get("WEB_IMAGE") or "").strip()
            if not target:
                found = _compose_check_images("")
                target = found[0] if found else ""
            if not target:
                return ""
            if executor_client.reads_via_executor():
                result = executor_client.read("image_baked_dlux", {"image": target})
                return _baked_from_output(result.get("baked_dlux_version"))
            return read_baked_dlux(target)
        except Exception:
            return ""

    return probe


def _dry_run(args, runtime, staged) -> int:
    """Resolve and verify what `dlux update` would apply, activating nothing.

    It holds the update lock too: a staged wheel unpacks into the volume's
    ``staging/``, where a running update keeps the release it is about to stage.
    """
    from . import dlux_release_source
    from .dlux_package_update import _discard, quarantine_message

    source = staged or dlux_release_source
    extra = {}
    if source is dlux_release_source and not args.version:
        extra["exclude"] = runtime.quarantined_versions()
    try:
        with runtime.package_operation_lock():
            candidate, unpacked = source.obtain(
                args.version, channel=_resolved_channel(runtime), **extra,
            )
            _discard(unpacked)
    except Exception as exc:
        print(f"✖ {stack_schema_way_out(str(exc), runtime, baked=_baked_version_probe(args), compose_files=_active_files(args)) or exc}",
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
        print(f"⟳ {message}", flush=True)
        if " " in message:  # A step without a message says only its name.
            report.note(message)

    before_swap = _pre_update_backup(args)
    restart_problem = _restart_problem(args, services)

    try:
        if args.mode == "rollback":
            result = rollback_package_update(
                runtime, restart=restart, health_check=health_check, progress=progress,
                before_swap=before_swap, restart_problem=restart_problem,
                baked_version=_baked_version_probe(args),
                target_version=args.version, force=args.force, on_step=report.step,
            )
        else:
            result = apply_package_update(
                runtime, restart=restart, health_check=health_check,
                target_version=args.version, progress=progress, before_swap=before_swap,
                restart_problem=restart_problem,
                retry_quarantined=args.retry_quarantined, baked_version=_baked_version_probe(args),
                on_step=report.step,
                **({"source": staged} if staged else {}),
            )
    except Exception as exc:  # Whoever started it from the panel sees no traceback here.
        result = PackageUpdateResult(
            ok=False, critical=report.swapped, detail=traceback.format_exc(),
            message=f"Composer stopped {report.where()}: {type(exc).__name__}: {exc}",
        )

    if not result.ok and not result.critical:
        # The report is what DjangoLux shows for a panel-started update.
        result.message = stack_schema_way_out(
            result.message, runtime, baked=_baked_version_probe(args), compose_files=_active_files(args),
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


# --- `composer dlux channel` -------------------------------------------------
# Reporting and requesting only. Composer never writes the policy itself: the
# DjangoLux worker owns that file because it owns the database row it mirrors,
# and two writers of one policy is how a deployment ends up disagreeing with
# itself about which releases it may install.

def parse_dlux_channel_args(argv):
    parser = argparse.ArgumentParser(
        prog="composer dlux channel",
        description="Report or change the DjangoLux release channel for this deployment.",
    )
    parser.add_argument(
        "channel", nargs="?", default="", choices=["", "stable", "beta"],
        help="Channel to request. Omit to report the current one.",
    )
    parser.add_argument(
        "--runtime-root",
        default=os.environ.get("DLUX_UPDATE_RUNTIME_ROOT", DEFAULT_RUNTIME_ROOT),
        help="DjangoLux runtime volume root",
    )
    parser.add_argument("-f", "--file", help="Alternate compose file")
    parser.add_argument("-d", "--dev", action="store_true", help="Use compose.dev.yml")
    parser.add_argument("--no-delegate", action="store_true", help=argparse.SUPPRESS)
    args = parser.parse_args(argv)
    args.action = "channel"
    args.version = ""
    args.check = False
    args.mode = "apply"
    args.status_file = None
    args.availability_file = None
    return args


def run_dlux_channel(args, argv=None) -> int:
    from . import dlux_channel

    runtime = DluxRuntime(args.runtime_root)
    if not runtime.exists():
        return _without_the_runtime_volume(args, argv)

    if args.channel:
        try:
            request = dlux_channel.request_channel(runtime.state_dir, args.channel)
        except dlux_channel.ChannelError as exc:
            print(f"✖ {exc}", file=sys.stderr)
            return 2
        except OSError as exc:
            print(f"✖ Could not write the channel request: {exc}", file=sys.stderr)
            return 2
        print(
            f"✔ Requested the {request['channel']} channel. The DjangoLux worker "
            "applies it on its next tick; re-run 'composer dlux channel' to confirm."
        )
        return 0

    status = dlux_channel.describe(runtime.state_dir)
    installed, verified, pointer_problem = _installed_or_problem(runtime)
    if pointer_problem:
        print(f"✖ {pointer_problem}", file=sys.stderr)
    print(f"Channel:   {status['channel']}")
    if installed:
        note = "" if verified else " (baked into the image, as recorded; not verified)"
        print(f"Installed: DjangoLux {installed}{note}")
    if status["pending"]:
        print(f"Pending:   {status['pending']} (requested, not yet applied by the worker)")
    if status["failed"]:
        print(f"✖ Last change failed: {status['failed']}", file=sys.stderr)
        return 1
    if status["error"]:
        print(f"✖ {status['error']}", file=sys.stderr)
        return 1
    return 1 if pointer_problem else 0
