"""Previews of the repairs that change which settings reach the services: front proxies, relay, update policy, keys, sign-in, HTTPS and old defaults."""

from __future__ import annotations

from ..agent_protocol import redact_text
from .documents import MAX_DIFF_CHARS, MAX_MESSAGE_CHARS


def _front_proxy_repair(launcher):
    """Caddy's trusted front proxies read from DLUX_FRONT_PROXY, which `check --fix` sets up."""
    from .. import front_proxy

    try:
        outcome = front_proxy.preview(".", launcher._maintenance_compose_files())
    except Exception as exc:
        return [{"name": "front-proxy", "files": [], "diff": "",
                 "note": redact_text(str(exc))[:MAX_MESSAGE_CHARS]}]
    if not outcome["files"] and not outcome["note"]:
        return []
    return [{
        "name": "front-proxy",
        "files": outcome["files"],
        "diff": redact_text(outcome["diff"])[:MAX_DIFF_CHARS],
        "note": redact_text(outcome["note"])[:MAX_MESSAGE_CHARS],
    }]


def _relay_env_repair(launcher):
    """The relay's settings shared with web and worker, which `check --fix` sets up."""
    from .. import relay_env

    try:
        outcome = relay_env.preview(".", launcher._maintenance_compose_files())
    except Exception as exc:
        return [{"name": "relay-env", "files": [], "diff": "",
                 "note": redact_text(str(exc))[:MAX_MESSAGE_CHARS]}]
    if not outcome["files"]:
        return []
    return [{
        "name": "relay-env",
        "files": outcome["files"],
        "diff": redact_text(outcome["diff"])[:MAX_DIFF_CHARS],
        "note": redact_text(outcome["note"])[:MAX_MESSAGE_CHARS],
    }]


def _update_policy_repair(launcher):
    """DLUX_UPDATE_POLICY passed to web, worker and the resident pair, which `check --fix` sets up."""
    from .. import update_policy_env

    try:
        outcome = update_policy_env.preview(".", launcher._maintenance_compose_files())
    except Exception as exc:
        return [{"name": "update-policy", "files": [], "diff": "",
                 "note": redact_text(str(exc))[:MAX_MESSAGE_CHARS]}]
    if not outcome["files"]:
        return []
    return [{
        "name": "update-policy",
        "files": outcome["files"],
        "diff": redact_text(outcome["diff"])[:MAX_DIFF_CHARS],
        "note": redact_text(outcome["note"])[:MAX_MESSAGE_CHARS],
    }]


def _dlux_key_repair(launcher):
    """DLUX_KEY passed beside DJANGO_SECRET_KEY, which `check --fix` does. A key is only created at a terminal."""
    from .. import dlux_key_env

    try:
        outcome = dlux_key_env.preview(".", launcher._maintenance_compose_files())
        # The version asks Docker, so only when there is a line to add.
        if not outcome["files"] or not launcher._stack_on_dlux(dlux_key_env.FLOOR):
            return []
    except Exception as exc:
        return [{"name": "dlux-key", "files": [], "diff": "",
                 "note": redact_text(str(exc))[:MAX_MESSAGE_CHARS]}]
    if not outcome["files"]:
        return []
    return [{
        "name": "dlux-key",
        "files": outcome["files"],
        "diff": redact_text(outcome["diff"])[:MAX_DIFF_CHARS],
        "note": "DLUX_KEY is passed beside DJANGO_SECRET_KEY. The key itself is created only by './start.sh check "
                "--fix' at a terminal on the server, which shows it once.",
    }]


def _signin_env_repair(launcher):
    """The Google and Apple sign-in values passed to web and worker, which `check --fix` does."""
    from .. import signin_env

    try:
        outcome = signin_env.preview(
            ".", launcher._maintenance_compose_files(), launcher._compose_env_with_secrets())
        if not outcome["files"] or not launcher._stack_on_dlux(signin_env.FLOOR):
            return []
    except Exception as exc:
        return [{"name": "signin-env", "files": [], "diff": "",
                 "note": redact_text(str(exc))[:MAX_MESSAGE_CHARS]}]
    return [{
        "name": "signin-env",
        "files": outcome["files"],
        "diff": redact_text(outcome["diff"])[:MAX_DIFF_CHARS],
        "note": "The sign-in values in the secrets file are passed to web and worker.",
    }]


def _https_repair(launcher):
    """Caddy set up for CADDY_HTTPS and CADDY_BIND, which `check --fix` does."""
    from .. import edge

    try:
        outcome = edge.inspect(".", launcher._maintenance_compose_files(), launcher._compose_env_with_secrets())
    except Exception as exc:
        return [{"name": "https", "files": [], "diff": "", "note": redact_text(str(exc))[:MAX_MESSAGE_CHARS]}]
    if not outcome["files"]:
        return []
    return [{
        "name": "https",
        "files": outcome["files"],
        "diff": redact_text(outcome["diff"])[:MAX_DIFF_CHARS],
        "note": "Caddy serves what CADDY_HTTPS and CADDY_BIND in the secrets file ask for.",
    }]


def _admin_pass_repair(launcher):
    """The old `admin` default dropped from ADMIN_PASS, which `check --fix` does."""
    from .. import admin_pass_env

    try:
        outcome = admin_pass_env.preview(".", launcher._maintenance_compose_files())
    except Exception as exc:
        return [{"name": "admin-pass-default", "files": [], "diff": "",
                 "note": redact_text(str(exc))[:MAX_MESSAGE_CHARS]}]
    if not outcome["files"]:
        return []
    return [{
        "name": "admin-pass-default",
        "files": outcome["files"],
        "diff": redact_text(outcome["diff"])[:MAX_DIFF_CHARS],
        "note": "ADMIN_PASS is passed with no default, as DjangoLux's scaffold passes it; the secrets file is not "
                "read or changed.",
    }]


def _celery_env_repair(launcher):
    """The old scaffold's CELERY_* lines no service reads, which `check --fix` removes."""
    from .. import celery_env

    try:
        outcome = celery_env.preview(".", launcher._maintenance_compose_files())
    except Exception as exc:
        return [{"name": "celery-env", "files": [], "diff": "",
                 "note": redact_text(str(exc))[:MAX_MESSAGE_CHARS]}]
    if not outcome["files"]:
        return []
    return [{
        "name": "celery-env",
        "files": outcome["files"],
        "diff": redact_text(outcome["diff"])[:MAX_DIFF_CHARS],
        "note": "No service runs Celery; a settings file that still reads these keys falls back to the same values.",
    }]
