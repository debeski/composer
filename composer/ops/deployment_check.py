"""The check, its repair preview and the apply: what `check --fix` would change, the digest of the files it was computed from, and running it only while that digest holds."""

from __future__ import annotations

from pathlib import Path

from ..agent_protocol import redact_text
from .documents import _trim, MAX_DIFF_CHARS, MAX_MESSAGE_CHARS
from .settings_repairs import (
    _admin_pass_repair, _celery_env_repair, _dlux_key_repair, _front_proxy_repair, _https_repair, _relay_env_repair,
    _signin_env_repair, _update_policy_repair,
)
from .stack_repairs import (
    _celery_repair, _composer_pin_repair, _lifecycle_repairs, _maintenance_repair, _redis_repairs, _send_files_repair,
    _stack_owner_repair, _stamp_repair, _worker_repair,
)


def _run_check(runtime) -> dict:
    from .. import executor_client

    if executor_client.executor_configured():
        result = executor_client.send_request('deployment_check', {
            'dev': bool(getattr(runtime.args, 'dev', False)), 'file': getattr(runtime.args, 'file', None) or '',
        })
        if result.get('state') == 'succeeded' and isinstance(result.get('report'), dict):
            return result['report']
        detail = str(result.get('detail') or '')
        if result.get('state') == 'failed' and detail:
            # The executor ran the check and says why it has no report: an
            # update would not change that, so do not advise one.
            raise ValueError('Deployment check failed in the executor: ' + detail)
        raise ValueError('Deployment check could not run in the executor. Update both Composer resident services and retry. '
                         + detail)
    return _run_check_local(runtime)


def _run_check_local(runtime) -> dict:
    """`composer check` plus the repairs it would apply. Read-only: never `--fix`.

    One operation on purpose. Splitting "what is wrong" from "what would fix it"
    made the card ask the operator to run two things to learn one answer, and the
    apply needs the preview's digest anyway.
    """
    from types import SimpleNamespace

    from ..launcher import DockerComposeLauncher

    launcher = DockerComposeLauncher()
    launcher.resident_check = True
    args = SimpleNamespace(
        file=getattr(runtime.args, "file", None),
        dev=getattr(runtime.args, "dev", False),
        fix=False, yes=False, deep=False,
        deep_service="web", deep_command="python manage.py dlux_doctor",
        json=True, beta=False, stable=False,
    )
    results, _fixed = launcher.collect_checkup(args)
    repairs, digest = _dry_run_repairs(launcher, args, results)
    return {
        "exit_code": 1 if any(r.get("level") == "fail" for r in results) else 0,
        "composer_version": launcher.composer_version,
        "findings": _trim(results),
        "repairs": repairs,
        "compose_digest": digest,
    }


def compose_digest(launcher) -> str:
    """Fingerprint of the deployment files a preview was computed from.

    An apply must not write a diff nobody saw: DjangoLux hands this value back,
    and a file edited in between makes the digests disagree and the apply refuse.
    """
    import hashlib

    from ..maintenance_migration import CADDYFILE, LEGACY_PAGE, NGINX_TEMPLATE

    digest = hashlib.sha256()
    # The proxy files too: the maintenance-page repair rewrites them.
    proxy_files = [str(path) for path in (CADDYFILE, NGINX_TEMPLATE, LEGACY_PAGE) if path.is_file()]
    for name in sorted(launcher.active_compose_files or []) + proxy_files:
        digest.update(name.encode("utf-8"))
        try:
            digest.update(Path(name).read_bytes())
        except OSError:
            digest.update(b"<unreadable>")
    return digest.hexdigest()


#: The guarded transforms `check --fix` runs that can also be previewed. Each is
#: dry-run first by contract (`apply=False` computes the candidate and diffs it).
_PREVIEWABLE = (
    ("agent-enable", "enable_agent"),
    ("executor-enable", "enable_executor"),
    ("resident-block", "enable_executor"),
    ("post-start-label", "enable_post_start_label"),
    ("dlux-runtime", "migrate_dlux_updater"),
    ("restart-labels", "normalize_restart_labels"),
)


def _checkup_args(runtime, *, fix=False):
    from types import SimpleNamespace

    return SimpleNamespace(
        file=getattr(runtime.args, "file", None),
        dev=getattr(runtime.args, "dev", False),
        fix=fix, yes=True, deep=False,
        deep_service="web", deep_command="python manage.py dlux_doctor",
        json=True, beta=False, stable=False,
    )


def _preview_fixes(runtime) -> dict:
    """Kept for DjangoLux 1.9.2, whose card asks for the preview separately."""
    return _run_check(runtime)


def _dry_run_repairs(launcher, args, results=None):
    """(repairs, compose digest) — what `check --fix` would change. Writes nothing.

    The last entries say what an apply then does to the running stack: the
    services it stops and removes, and the ones it recreates (``results`` are
    the findings the preview was computed with).
    """
    from .. import agent_installer

    compose_file = args.file or ""
    repairs = []
    seen_diffs = set()
    for name, helper in _PREVIEWABLE:
        function = getattr(agent_installer, helper, None)
        if function is None:
            continue
        try:
            outcome = function(".", compose_file=compose_file, apply=False, include_diff=True)
        except Exception as exc:  # a transform that refuses is not a crash
            repairs.append({"name": name, "files": [], "diff": "", "note": redact_text(str(exc))[:MAX_MESSAGE_CHARS]})
            continue
        if not outcome.get("files"):
            continue
        diff = redact_text(str(outcome.get("diff") or ""))[:MAX_DIFF_CHARS]
        if diff and diff in seen_diffs:
            # Two helpers can produce the same repair (the resident block is
            # reached through executor enable); show it once.
            continue
        seen_diffs.add(diff)
        repairs.append({
            "name": name,
            "files": [str(f) for f in outcome.get("files") or []],
            "diff": diff,
            "note": "; ".join(str(w) for w in outcome.get("warnings") or [])[:MAX_MESSAGE_CHARS],
        })
    repairs.extend(_maintenance_repair(launcher))
    repairs.extend(_front_proxy_repair(launcher))
    repairs.extend(_relay_env_repair(launcher))
    repairs.extend(_update_policy_repair(launcher))
    repairs.extend(_dlux_key_repair(launcher))
    repairs.extend(_signin_env_repair(launcher))
    repairs.extend(_https_repair(launcher))
    repairs.extend(_admin_pass_repair(launcher))
    repairs.extend(_celery_env_repair(launcher))
    repairs.extend(_redis_repairs(launcher, results))
    repairs.extend(_worker_repair(launcher))
    repairs.extend(_celery_repair(launcher))
    repairs.extend(_send_files_repair(launcher))
    repairs.extend(_stamp_repair(launcher))
    repairs.extend(_composer_pin_repair(launcher))
    from .. import stack_files

    if stack_files.in_repository("."):
        repairs = [
            stack_files.for_the_repository(
                repair, stack_files.set_dlux_key()["fix"]
                if repair["name"] == "dlux-key" and repair["files"] and not launcher._dlux_key_value() else "")
            for repair in repairs
        ]
    repairs.extend(_stack_owner_repair(launcher))
    repairs.extend(_lifecycle_repairs(launcher, args, results))
    return repairs, compose_digest(launcher)


def _apply_fixes(runtime, request) -> dict:
    """Run `check --fix` for real, but only against the files the preview saw."""
    from ..launcher import DockerComposeLauncher

    expected = str(request.get("compose_digest") or "").strip().lower()
    if len(expected) != 64 or any(c not in "0123456789abcdef" for c in expected):
        raise ValueError("This repair must be previewed before it is applied.")
    from ..checkup import failed_repairs

    launcher = DockerComposeLauncher()
    launcher.resident_check = True
    args = _checkup_args(runtime, fix=True)
    # resolve_active_compose_files() is what fills the file list the digest is
    # taken over; collect_checkup does it too, but the guard has to come first.
    launcher.compose_file = args.file
    launcher.dev_mode = args.dev
    launcher.resolve_active_compose_files()
    actual = compose_digest(launcher)
    if actual != expected:
        raise ValueError(
            "The deployment files changed since the preview, so the repair was not "
            "applied. Run the preview again and review the new changes."
        )
    # Both resident services mount the project read-only; the executor is the
    # only one that can start a container able to write it. Delegate when it is
    # there, and fall back to applying in-process on a legacy agent-only stack
    # (where this process IS the one with Docker authority).
    from .. import executor_client

    if executor_client.executor_configured():
        import uuid

        from ..executor_protocol import FINDINGS_REMAIN

        exit_code, detail = executor_client.run_operation(
            "check_fix", {"compose_digest": expected}, operation_id=str(uuid.uuid4()),
        )
        if exit_code not in (0, FINDINGS_REMAIN):
            raise ValueError(detail or f"The repair could not be applied (exit {exit_code}).")
        try:
            return _run_check(runtime)
        except ValueError as exc:
            raise ValueError(f"The repairs were applied, but the check after them did not run. {exc}") from exc
    results, fixed = launcher.collect_checkup(args)
    failed = failed_repairs(results, fixed)
    if failed:
        raise ValueError(" ".join(str(entry.get("message") or "") for entry in failed))
    return {
        "exit_code": 1 if any(r.get("level") == "fail" for r in results) else 0,
        "composer_version": launcher.composer_version,
        "findings": _trim(results),
        "repairs": [
            {"name": str(f.get("name") or ""), "files": [], "diff": "",
             "note": redact_text(str(f.get("message") or ""))[:MAX_MESSAGE_CHARS]}
            for f in fixed
        ],
        "compose_digest": compose_digest(launcher),
    }
