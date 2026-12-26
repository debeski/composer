"""What the agent and the control plane say to each other: the fields of an event and a command, their limits, and the redaction of every text."""

import json
import os
import re
import uuid
from datetime import datetime
from typing import Any, Dict


SCHEMA_VERSION = 1
MAX_COMMAND_BYTES = 65536
MAX_EVENT_TEXT = 32768
REMOTE_ACTIONS = frozenset({
    "dlux.image_update",
    "dlux.package_update",
    "dlux.backup.create",
    "composer.restart",
    "composer.recovery_deploy",
    "agent.rotate_credentials",
})
TERMINAL_STATES = frozenset({"succeeded", "failed", "cancelled"})
COMMAND_FIELDS = frozenset(
    {"schema_version", "operation_id", "action", "created_at", "deadline_at", "actor", "payload"}
)
_SENSITIVE_RE = re.compile(
    r"(?i)(authorization|password|passwd|secret|token|api[_-]?key)"
    r"(\s*[:=]\s*)([^\s,;]+)"
)
# A target version becomes a directory name under releases/, so it is validated
# here rather than trusted: digits, dots and the usual PEP 440 suffix characters.
_VERSION_RE = re.compile(r"[0-9]+(?:\.[0-9]+)*(?:[.-]?(?:a|b|rc|post|dev)[0-9]+)?")
_AUTHORIZATION_RE = re.compile(
    r"(?i)(authorization\s*[:=]\s*)[^\r\n,;]+"
)


class ProtocolError(ValueError):
    pass


def utc_now() -> str:
    return datetime.now().astimezone().isoformat()


def _bounded_text(value: Any, limit: int) -> str:
    return str(value or "").replace("\x00", "").strip()[:limit]


def _timestamp(value: Any, label: str) -> tuple[str, datetime]:
    text = _bounded_text(value, 64)
    try:
        parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError as exc:
        raise ProtocolError(f"{label} must be an ISO-8601 timestamp.") from exc
    if parsed.tzinfo is None:
        raise ProtocolError(f"{label} must include a timezone.")
    return text, parsed


def _require_payload_fields(payload: Dict[str, Any], allowed: set[str]):
    unexpected = set(payload) - allowed
    if unexpected:
        raise ProtocolError(f"Unsupported payload field: {sorted(unexpected)[0]}.")


def validate_command(value: Any) -> Dict[str, Any]:
    if not isinstance(value, dict):
        raise ProtocolError("Command must be a JSON object.")
    try:
        encoded = json.dumps(value, separators=(",", ":")).encode("utf-8")
    except (TypeError, ValueError) as exc:
        raise ProtocolError("Command is not valid JSON.") from exc
    if len(encoded) > MAX_COMMAND_BYTES:
        raise ProtocolError("Command exceeds the 64 KiB limit.")
    if value.get("schema_version") != SCHEMA_VERSION:
        raise ProtocolError("Unsupported command schema version.")
    unexpected = set(value) - COMMAND_FIELDS
    if unexpected:
        raise ProtocolError(f"Unsupported command field: {sorted(unexpected)[0]}.")

    raw_id = str(value.get("operation_id") or "").strip()
    try:
        operation_id = str(uuid.UUID(raw_id))
    except (ValueError, AttributeError) as exc:
        raise ProtocolError("operation_id must be a UUID.") from exc

    action = str(value.get("action") or "").strip()
    if action not in REMOTE_ACTIONS:
        raise ProtocolError(f"Unsupported remote action: {action or '<empty>'}.")
    payload = value.get("payload") or {}
    if not isinstance(payload, dict):
        raise ProtocolError("Command payload must be an object.")

    if action == "dlux.image_update":
        _require_payload_fields(payload, {"backup_mode"})
        mode = str(payload.get("backup_mode") or "data").strip().lower()
        if mode not in {"data", "full", "skip"}:
            raise ProtocolError("backup_mode must be data, full, or skip.")
        payload = {"backup_mode": mode}
    elif action == "dlux.package_update":
        # Inline DjangoLux package update: composer stages the release into the
        # runtime volume and flips active.json. Whether a release may be applied
        # inline at all is the release manifest's call (`inline_safe`), not this
        # protocol's — composer refuses at execution time, not at validation time.
        _require_payload_fields(payload, {"mode", "target_version", "backup_mode"})
        mode = str(payload.get("mode") or "").strip().lower()
        if mode not in {"apply", "rollback"}:
            raise ProtocolError("package_update mode must be apply or rollback.")
        target = str(payload.get("target_version") or "").strip()
        if target and not _VERSION_RE.fullmatch(target):
            raise ProtocolError("target_version must be a release version or empty.")
        backup = str(payload.get("backup_mode") or "data").strip().lower()
        if backup not in {"data", "full", "skip"}:
            raise ProtocolError("backup_mode must be data, full, or skip.")
        payload = {"mode": mode, "target_version": target, "backup_mode": backup}
    elif action == "dlux.backup.create":
        _require_payload_fields(payload, {"backup_mode"})
        mode = str(payload.get("backup_mode") or "data").strip().lower()
        if mode not in {"data", "full"}:
            raise ProtocolError("backup_mode must be data or full.")
        payload = {"backup_mode": mode}
    elif action == "composer.restart":
        _require_payload_fields(payload, {"service"})
        service = str(payload.get("service") or "").strip()
        if service and not re.fullmatch(r"[A-Za-z0-9_-]+", service):
            raise ProtocolError("Restart service name is invalid.")
        payload = {"service": service}
    elif action == "composer.recovery_deploy":
        _require_payload_fields(payload, {"force", "reason"})
        force = payload.get("force", False)
        if not isinstance(force, bool):
            raise ProtocolError("force must be a JSON boolean.")
        payload = {
            "force": force,
            "reason": _bounded_text(payload.get("reason"), 1000),
        }
        if not payload["reason"]:
            raise ProtocolError("A recovery deployment requires a reason.")
    else:
        _require_payload_fields(payload, set())
        payload = {}

    created_at, created = _timestamp(value.get("created_at"), "created_at")
    deadline_at, deadline = _timestamp(value.get("deadline_at"), "deadline_at")
    if deadline < created:
        raise ProtocolError("deadline_at cannot precede created_at.")

    actor = value.get("actor") or {}
    if not isinstance(actor, dict):
        actor = {}
    return {
        "schema_version": SCHEMA_VERSION,
        "operation_id": operation_id,
        "action": action,
        "created_at": created_at,
        "deadline_at": deadline_at,
        "actor": {
            "id": _bounded_text(actor.get("id"), 150),
            "display": _bounded_text(actor.get("display"), 200),
        },
        "payload": payload,
    }


def inherited_secret_values() -> list[str]:
    keys = str(os.environ.get("COMPOSER_INHERITED_SECRET_KEYS") or "").split(",")
    values = []
    for key in keys:
        key = key.strip()
        value = os.environ.get(key) if key else None
        # A log may show a quoted value without its quotes.
        values += {text for text in (value, str(value or "").strip().strip("'\"")) if text and len(text) >= 4}
    return sorted(set(values), key=len, reverse=True)


def _tail_window(text: str, limit: int, pad: int) -> str:
    """The end of ``text``: at most ``limit + pad`` characters, starting on a whole line.

    Cutting mid-line could leave the tail of a secret, or a ``password=`` whose
    key was cut off, that the redaction below no longer recognises; a window
    with no line break drops ``pad`` characters instead (longer than any secret).
    """
    if len(text) <= limit:
        return text
    window = text[-(limit + pad):]
    newline = window.find("\n")
    return window[newline + 1:] if newline != -1 else window[pad:]


def redact_text(value: Any, limit: int = MAX_EVENT_TEXT, *, keep: str = "head") -> str:
    """``value`` as text with secrets masked, at most ``limit`` characters.

    ``keep="head"`` keeps the start; ``keep="tail"`` keeps the end (logs, where
    the newest lines matter) and cuts on a line boundary.
    """
    secrets = inherited_secret_values()
    if keep == "tail":
        text = str(value or "").replace("\x00", "").strip()
        pad = max([256] + [len(secret) + 1 for secret in secrets])
        text = _tail_window(text, limit, pad)
    else:
        text = _bounded_text(value, limit)
    for secret in secrets:
        text = text.replace(secret, "[REDACTED]")
    text = _AUTHORIZATION_RE.sub(
        lambda match: f"{match.group(1)}[REDACTED]",
        text,
    )
    text = _SENSITIVE_RE.sub(lambda match: f"{match.group(1)}{match.group(2)}[REDACTED]", text)
    if keep == "tail" and len(text) > limit:
        text = _tail_window(text, limit, 0)
    return text
