"""Typed contract for the private agent -> executor Unix socket.

The executor is the only holder of Docker authority. The network-facing agent
sends a small, fixed set of typed requests for control-plane-initiated
operations; the executor re-validates every one (defense in depth) and refuses
anything else. A ``protocol_version`` handshake makes a transient agent/executor
version skew fail safe instead of misinterpreting an operation.

Image updates are NOT socket requests: they stay file-triggered and are executed
by the executor's watcher loop. Backups are DjangoLux-side (no Docker). Inline
DjangoLux package updates are the one file-triggered flow that does travel this
way, because it needs both halves: the agent has the egress to fetch and verify
the wheel, the executor has the Docker authority to swap and health-gate it. The
agent sends only what the executor cannot derive locally — version, filename and
the digest the staged bytes must hash to.
"""

import json
import re
import uuid
from typing import Any, Callable, Dict

from .agent_protocol import ProtocolError, redact_text

# Bumped only on an incompatible request/result shape change. The executor
# rejects any request whose protocol_version does not exactly equal this.
EXECUTOR_PROTOCOL_VERSION = 1

# Bound the framed request/result the same way commands are bounded (64 KiB).
MAX_EXECUTOR_MESSAGE_BYTES = 65536
# The 4-byte big-endian length prefix caps a frame body well under the limit.
_LENGTH_PREFIX_BYTES = 4

# The agent-initiated Docker operations that travel over the socket. Note the
# absence of image_update (file-triggered), backup (DLUX-side), and
# rotate_credentials (agent-local) — none of them belong on this surface.
# The reads the agent needs from Docker. They return only the fields the agent
# uses, so the agent needs no Docker API of its own: a container inspect would
# hand it every service's environment. They do not wait on the write lease.
READ_OPS = frozenset({"services_state", "logs_tail", "image_digests", "image_baked_dlux"})

EXECUTOR_OPS = frozenset(
    {"start", "stop", "restart", "recreate", "recovery_deploy", "dlux_package_apply", "dlux_package_rollback", "check_fix", "agent_update", "deployment_check"}
) | READ_OPS

# Bounds a log request may ask for.
LOG_LINES_MAX = 1000

REQUEST_FIELDS = frozenset({"protocol_version", "operation_id", "op", "payload"})
RESULT_STATES = frozenset({"succeeded", "failed", "rejected"})
#: The exit code of ``check_fix`` when every repair worked and a problem is left that `check --fix` does not repair.
FINDINGS_REMAIN = 4

_SERVICE_RE = re.compile(r"[A-Za-z0-9_-]+")
# Mirrors dlux_release_source's wheel and version shapes. A filename cannot
# carry a path separator, so the executor's join into downloads/ is confined by
# the protocol itself rather than by the code that later reads it.
_WHEEL_RE = re.compile(r"^django_lux-[0-9][A-Za-z0-9._+-]{0,96}\.whl$")
_PACKAGE_VERSION_RE = re.compile(r"^[0-9]+(?:\.[0-9]+)*(?:[.-]?(?:a|b|rc|post|dev)[0-9]+)?$")
_TOKEN_RE = re.compile(r"[A-Za-z0-9_-]{8,64}")
_SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
_COMPOSE_FILE_RE = re.compile(r"[A-Za-z0-9_-][A-Za-z0-9_.-]*\.ya?ml")
# A Docker image reference: registry/repo[:tag][@sha256:digest], no spaces or flags.
_IMAGE_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._/:@-]{0,254}")


def _clip(value: Any, limit: int) -> str:
    return str(value or "").replace("\x00", "").strip()[:limit]


def _require_payload_fields(payload: Dict[str, Any], allowed: set) -> None:
    unexpected = set(payload) - allowed
    if unexpected:
        raise ProtocolError(f"Unsupported payload field: {sorted(unexpected)[0]}.")


def _compose_target(payload: Dict[str, Any]) -> Dict[str, Any]:
    """The ``dev``/``file`` pair naming which Compose files of the project to read."""
    if not isinstance(payload.get("dev", False), bool):
        raise ProtocolError("dev must be a JSON boolean.")
    filename = payload.get("file", "")
    if (not isinstance(filename, str) or "/" in filename or "\\" in filename
            or (filename and not _COMPOSE_FILE_RE.fullmatch(filename))):
        raise ProtocolError("file must be a Compose filename in the project directory.")
    return {"dev": payload.get("dev", False), "file": filename}


def validate_executor_request(value: Any) -> Dict[str, Any]:
    """Parse and validate an agent->executor request. Raises ``ProtocolError``.

    This is the security boundary: the executor calls this on every request and
    executes nothing that does not pass. It never trusts the agent to have
    validated first.
    """
    if not isinstance(value, dict):
        raise ProtocolError("Executor request must be a JSON object.")
    try:
        encoded = json.dumps(value, separators=(",", ":")).encode("utf-8")
    except (TypeError, ValueError, RecursionError) as exc:
        raise ProtocolError("Executor request is not valid JSON.") from exc
    if len(encoded) > MAX_EXECUTOR_MESSAGE_BYTES:
        raise ProtocolError("Executor request exceeds the 64 KiB limit.")

    # Version handshake first: refuse anything we do not exactly speak, so a
    # skewed agent can never coax an older executor into guessing.
    version = value.get("protocol_version")
    # Exactly the integer: `True` and `1.0` compare equal to 1 but are not it.
    if type(version) is not int or version != EXECUTOR_PROTOCOL_VERSION:
        raise ProtocolError("Unsupported executor protocol version.")

    unexpected = set(value) - REQUEST_FIELDS
    if unexpected:
        raise ProtocolError(f"Unsupported request field: {sorted(unexpected)[0]}.")

    raw_id = str(value.get("operation_id") or "").strip()
    try:
        operation_id = str(uuid.UUID(raw_id))
    except (ValueError, AttributeError) as exc:
        raise ProtocolError("operation_id must be a UUID.") from exc

    op = str(value.get("op") or "").strip()
    if op not in EXECUTOR_OPS:
        raise ProtocolError(f"Unsupported executor op: {op or '<empty>'}.")

    payload = value.get("payload") or {}
    if not isinstance(payload, dict):
        raise ProtocolError("Executor request payload must be an object.")

    if op == "restart":
        _require_payload_fields(payload, {"service"})
        service = _clip(payload.get("service"), 200)
        if service and not _SERVICE_RE.fullmatch(service):
            raise ProtocolError("Restart service name is invalid.")
        payload = {"service": service}
    elif op in ("start", "stop", "recreate"):
        _require_payload_fields(payload, {"service"})
        service = _clip(payload.get("service"), 200)
        if not service or not _SERVICE_RE.fullmatch(service):
            raise ProtocolError(f"{op.capitalize()} needs one valid service name.")
        payload = {"service": service}
    elif op == "recovery_deploy":
        _require_payload_fields(payload, {"force", "reason"})
        force = payload.get("force", False)
        if not isinstance(force, bool):
            raise ProtocolError("force must be a JSON boolean.")
        reason = _clip(payload.get("reason"), 1000)
        if not reason:
            raise ProtocolError("A recovery deployment requires a reason.")
        payload = {"force": force, "reason": reason}
    elif op == "dlux_package_apply":
        _require_payload_fields(payload, {"version", "filename", "sha256"})
        version = _clip(payload.get("version"), 64)
        filename = _clip(payload.get("filename"), 200)
        digest = _clip(payload.get("sha256"), 64).lower()
        if not _PACKAGE_VERSION_RE.fullmatch(version):
            raise ProtocolError("The package version is invalid.")
        if not _WHEEL_RE.fullmatch(filename):
            raise ProtocolError("The staged wheel filename is invalid.")
        if not _SHA256_RE.fullmatch(digest):
            raise ProtocolError("The staged wheel digest must be a SHA-256 hex string.")
        payload = {"version": version, "filename": filename, "sha256": digest}
    elif op == "dlux_package_rollback":
        _require_payload_fields(payload, set())
        payload = {}
    elif op == "agent_update":
        # The DjangoLux run token, so the detached helper can answer that run.
        _require_payload_fields(payload, {"token"})
        # Not clipped: a truncated token would acknowledge a DIFFERENT run, so
        # anything that is not exactly a token is refused.
        token = str(payload.get("token") or "").strip()
        if not _TOKEN_RE.fullmatch(token):
            raise ProtocolError("The operation token is invalid.")
        payload = {"token": token}
    elif op in ("deployment_check", "services_state"):
        _require_payload_fields(payload, {"dev", "file"})
        payload = _compose_target(payload)
    elif op == "logs_tail":
        _require_payload_fields(payload, {"dev", "file", "service", "lines"})
        target = _compose_target(payload)
        service = _clip(payload.get("service"), 200)
        if service and not _SERVICE_RE.fullmatch(service):
            raise ProtocolError("Log service name is invalid.")
        lines = payload.get("lines")
        if isinstance(lines, bool) or not isinstance(lines, int) or not 1 <= lines <= LOG_LINES_MAX:
            raise ProtocolError(f"lines must be an integer from 1 to {LOG_LINES_MAX}.")
        payload = {**target, "service": service, "lines": lines}
    elif op in ("image_digests", "image_baked_dlux"):
        _require_payload_fields(payload, {"image"})
        image = payload.get("image")
        if not isinstance(image, str) or not _IMAGE_RE.fullmatch(image):
            raise ProtocolError("image must be a Docker image reference.")
        payload = {"image": image}
    elif op == "check_fix":
        # The digest of the deployment files DjangoLux previewed. It is the only
        # input: the repair itself is whatever `check --fix` decides, and the
        # digest is what keeps that from being a repair nobody was shown.
        _require_payload_fields(payload, {"compose_digest"})
        digest = _clip(payload.get("compose_digest"), 64).lower()
        if not _SHA256_RE.fullmatch(digest):
            raise ProtocolError("The compose digest must be a SHA-256 hex string.")
        payload = {"compose_digest": digest}

    return {
        "protocol_version": EXECUTOR_PROTOCOL_VERSION,
        "operation_id": operation_id,
        "op": op,
        "payload": payload,
    }


def build_result(operation_id: str, state: str, *, exit_code: int = 0, detail: str = "") -> Dict[str, Any]:
    """Build a redacted, typed executor result. ``detail`` is always redacted."""
    if state not in RESULT_STATES:
        raise ProtocolError(f"Invalid executor result state: {state}.")
    return {
        "protocol_version": EXECUTOR_PROTOCOL_VERSION,
        "operation_id": _clip(operation_id, 64),
        "state": state,
        "exit_code": int(exit_code),
        "detail": redact_text(detail),
    }


def _frame_body(obj: Dict[str, Any]) -> bytes:
    return json.dumps(obj, separators=(",", ":")).encode("utf-8")


def encoded_size(obj: Dict[str, Any]) -> int:
    """Bytes ``obj`` takes as a frame body, the size the 64 KiB limit applies to."""
    return len(_frame_body(obj))


def encode_frame(obj: Dict[str, Any]) -> bytes:
    """Encode one length-prefixed JSON frame (4-byte big-endian length + body)."""
    body = _frame_body(obj)
    if len(body) > MAX_EXECUTOR_MESSAGE_BYTES:
        raise ProtocolError("Executor message exceeds the 64 KiB limit.")
    return len(body).to_bytes(_LENGTH_PREFIX_BYTES, "big") + body


def encode_result_frame(result: Dict[str, Any]) -> bytes:
    """Encode an executor result, or a ``failed`` result saying why it cannot travel.

    A result that is over the frame limit, or is not JSON, cannot be sent. Dropping
    it would leave the agent with nothing but a closed connection to report, so the
    agent gets a typed failure for the same operation instead.
    """
    try:
        return encode_frame(result)
    except ProtocolError:
        detail = (
            f"Executor result is {encoded_size(result)} bytes, over the "
            f"{MAX_EXECUTOR_MESSAGE_BYTES // 1024} KiB limit, so it was not sent."
        )
    except (TypeError, ValueError):
        detail = "Executor result could not be encoded as JSON, so it was not sent."
    operation_id = result.get("operation_id", "") if isinstance(result, dict) else ""
    return encode_frame(build_result(str(operation_id or ""), "failed", exit_code=1, detail=detail))


def read_frame(recv_exactly: Callable[[int], bytes]) -> Dict[str, Any]:
    """Read one bounded length-prefixed frame using ``recv_exactly(n) -> bytes``.

    ``recv_exactly`` must return exactly ``n`` bytes or raise. Kept transport-
    agnostic so it is unit-testable without a real socket.
    """
    header = recv_exactly(_LENGTH_PREFIX_BYTES)
    length = int.from_bytes(header, "big")
    if length <= 0:
        raise ProtocolError("Executor frame has a non-positive length.")
    if length > MAX_EXECUTOR_MESSAGE_BYTES:
        raise ProtocolError("Executor frame exceeds the 64 KiB limit.")
    body = recv_exactly(length)
    try:
        value = json.loads(body.decode("utf-8"))
    except (ValueError, UnicodeDecodeError, RecursionError) as exc:
        # RecursionError: a deeply nested frame must get a typed answer too.
        raise ProtocolError("Executor frame is not valid JSON.") from exc
    if not isinstance(value, dict):
        raise ProtocolError("Executor frame must be a JSON object.")
    return value
