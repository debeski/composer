"""Previews of the repairs that change the stack's shape: the maintenance page, routes, Redis, worker and celery, the schema stamp, the Composer pin, file owners, and the services an apply recreates."""

from __future__ import annotations

import os

from ..agent_protocol import redact_text
from .documents import MAX_DIFF_CHARS, MAX_MESSAGE_CHARS


def _lifecycle_repairs(launcher, args, results):
    """What an apply does to the running stack after the files: removals, then recreations."""
    planned = getattr(launcher, "planned_lifecycle", None)
    if planned is None:
        return []
    return [
        {"name": entry["name"], "files": [], "diff": "",
         "note": redact_text(str(entry.get("note") or ""))[:MAX_MESSAGE_CHARS]}
        for entry in planned(args, list(results or []))
    ]


def _maintenance_repair(launcher):
    """The stack schema 3 page move, which `check --fix` runs outside agent_installer."""
    from .. import maintenance_migration

    try:
        outcome = maintenance_migration.preview(".", launcher._maintenance_compose_files())
    except Exception as exc:
        return [{"name": "maintenance-page", "files": [], "diff": "",
                 "note": redact_text(str(exc))[:MAX_MESSAGE_CHARS]}]
    if not outcome["files"]:
        return []
    return [{
        "name": "maintenance-page",
        "files": outcome["files"],
        "diff": redact_text(outcome["diff"])[:MAX_DIFF_CHARS],
        "note": redact_text(outcome["note"])[:MAX_MESSAGE_CHARS],
    }]


def _send_files_repair(launcher):
    """The stack schema 6 proxy route, which `check --fix` adds once the stack is on DjangoLux 1.19."""
    from .. import send_files

    on_dlux = getattr(launcher, "_stack_on_dlux", None)
    try:
        outcome = send_files.preview(".", launcher._maintenance_compose_files())
        if outcome["files"] and (on_dlux is None or not on_dlux(send_files.FLOOR)):
            return []
    except Exception as exc:
        return [{"name": "send-files", "files": [], "diff": "", "note": redact_text(str(exc))[:MAX_MESSAGE_CHARS]}]
    if not outcome["files"]:
        return []
    return [{
        "name": "send-files",
        "files": outcome["files"],
        "diff": redact_text(outcome["diff"])[:MAX_DIFF_CHARS],
        "note": redact_text(outcome["note"])[:MAX_MESSAGE_CHARS],
    }]


def _redis_repairs(launcher, results=None):
    """Redis on RDB snapshots, and the recovery of a damaged append-only file, which `check --fix` applies."""
    from .. import redis_persistence

    entries = []
    if any(isinstance(r, dict) and r.get("name") == "redis-aof-corrupt" and r.get("level") == "fail"
           for r in results or []):
        entries.append({
            "name": "redis-aof-corrupt", "files": [], "diff": "",
            "note": "Stops redis and moves its damaged append-only files aside into aof-archive/<UTC time>/ on "
            "its own volume (kept, not deleted), with a one-off container that has no network; redis is then "
            "recreated on snapshots. Users sign in once more.",
        })
    try:
        outcome = redis_persistence.preview(".", launcher._maintenance_compose_files())
    except Exception as exc:
        return entries + [{"name": "redis-persistence", "files": [], "diff": "",
                           "note": redact_text(str(exc))[:MAX_MESSAGE_CHARS]}]
    wanted = any(isinstance(r, dict) and r.get("name") == "redis-persistence" and r.get("level") == "warn"
                 for r in results or [])
    if outcome["files"] or (wanted and outcome["note"]):
        entries.append({
            "name": "redis-persistence",
            "files": outcome["files"],
            "diff": redact_text(outcome["diff"])[:MAX_DIFF_CHARS],
            "note": redact_text(outcome["note"])[:MAX_MESSAGE_CHARS],
        })
    return entries


def _worker_repair(launcher):
    """The stack schema 5 `worker`, which `check --fix` adds outside agent_installer.

    Shown only when `check --fix` would add it now. On a stack that still has
    `dlux-updater` it follows that service's retirement, so it has no diff yet.
    """
    from .. import worker_migration

    if "dlux-updater" in set(getattr(launcher, "services", None) or []):
        return []
    compose_files = launcher._maintenance_compose_files()
    pending = worker_migration.pending(".", compose_files)
    if not any(pending.values()) or not hasattr(launcher, "_worker_fix_plan"):
        return []
    try:
        needed, blocked = launcher._worker_fix_plan(False, "")
        outcome = worker_migration.preview(".", compose_files) if needed else None
    except Exception as exc:
        blocked, outcome = str(exc), None
    if blocked:
        return [{"name": "task-worker", "files": [], "diff": "",
                 "note": redact_text(blocked)[:MAX_MESSAGE_CHARS]}]
    if not outcome or not outcome["files"]:
        return []
    return [{
        "name": "task-worker",
        "files": outcome["files"],
        "diff": redact_text(outcome["diff"])[:MAX_DIFF_CHARS],
        "note": redact_text(outcome["note"])[:MAX_MESSAGE_CHARS],
    }]


def _celery_repair(launcher):
    """The `celery` removal, which `check --fix` runs after the worker step.

    Shown under the same condition as `check --fix`: the stack has or is getting
    `worker`, and celery's image cannot run Celery.
    """
    from .. import worker_migration

    services = set(getattr(launcher, "services", None) or [])
    if "celery" not in services or not hasattr(launcher, "_celery_unusable"):
        return []
    try:
        if "worker" not in services:
            needed, _blocked = launcher._worker_fix_plan(False, "")
            if needed != "add":
                return []
        reason = launcher._celery_unusable()
        if not reason:
            return []
        outcome = worker_migration.celery_removal_preview(".", launcher._maintenance_compose_files())
    except Exception as exc:
        return [{"name": "celery", "files": [], "diff": "",
                 "note": redact_text(str(exc))[:MAX_MESSAGE_CHARS]}]
    if not outcome["files"]:
        return []
    return [{
        "name": "celery",
        "files": outcome["files"],
        "diff": redact_text(outcome["diff"])[:MAX_DIFF_CHARS],
        "note": redact_text(f"{reason} The Compose files are archived before celery is removed.")[:MAX_MESSAGE_CHARS],
    }]


def _stamp_repair(launcher):
    """The stack schema stamp repair, which `check --fix` runs after every other step."""
    from .. import stack_layout
    from ..stack_cleanup import StackCleanupError

    try:
        outcome = stack_layout.preview(".", launcher._maintenance_compose_files())
    except (OSError, ValueError, StackCleanupError) as exc:
        return [{"name": "stack-schema", "files": [], "diff": "",
                 "note": redact_text(f"Cannot plan the stack schema stamp repair: {exc}")[:MAX_MESSAGE_CHARS]}]
    notes = " ".join(outcome["notes"])
    if not outcome["files"]:
        return [{"name": "stack-schema", "files": [], "diff": "",
                 "note": redact_text(notes)[:MAX_MESSAGE_CHARS]}] if notes else []
    note = f"Restamps to stack schema {outcome['schema']}, after the other repairs. {notes}".strip()
    return [{
        "name": "stack-schema",
        "files": outcome["files"],
        "diff": redact_text(outcome["diff"])[:MAX_DIFF_CHARS],
        "note": redact_text(note)[:MAX_MESSAGE_CHARS],
    }]


def _composer_pin_repair(launcher):
    """`check --fix` pins the resident pair to an existing .composer-image (offline)."""
    from .. import agent_installer, image_pin

    lock = image_pin.read_lock(".")
    if lock is None or os.environ.get("COMPOSER_SELF_IMAGE", "").strip():
        return []
    try:
        outcome = agent_installer.pin_composer_image(
            ".", pin=lock, compose_file=getattr(launcher, "compose_file", None) or "",
            apply=False, include_diff=True,
        )
    except Exception as exc:
        return [{"name": "composer-pin", "files": [], "diff": "",
                 "note": redact_text(str(exc))[:MAX_MESSAGE_CHARS]}]
    if not outcome.get("files"):
        return []
    return [{
        "name": "composer-pin",
        "files": [str(f) for f in outcome["files"]],
        "diff": redact_text(str(outcome.get("diff") or ""))[:MAX_DIFF_CHARS],
        "note": f"Pin the resident pair to {lock.ref}.",
    }]


def _stack_owner_repair(launcher):
    """`check --fix` gives root-owned stack files back to the project folder's owner (``stack_owner``)."""
    from .. import stack_owner

    owner = stack_owner.project_owner(".")
    found = stack_owner.root_owned(".", extra=list(getattr(launcher, "active_compose_files", None) or []))
    if not found or owner is None:
        return []
    return [{
        "name": "stack-file-owner",
        "files": [entry.relative for entry in found][:200],
        "diff": "",
        "note": f"Give these files back to the project folder's owner ({owner[0]}:{owner[1]}): they are owned by "
                "root. Only the owner changes; links are not followed, and a file with more than one hard link "
                "is left alone.",
    }]
