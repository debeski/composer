"""Resident, trigger-driven updater loop for `composer agent watch`.

Composer stays a one-shot tool: this loop is a thin supervisor that watches a
trigger file and, on each new request, shells the existing `composer update`
pipeline (pull + version gate + recreate + health + post_start). Running the
update in a child process keeps all one-shot behavior (including per-run state
and exit codes) intact — no refactor of the launcher's run path.

Contract:
- Trigger file: JSON with a ``token`` field (any string), or any file (its
  ``mtime`` becomes the token). A changed token means "please update".
- Ack file: ``<trigger>.ack`` records the last processed token + child exit
  code + timestamp, so a request is processed once and survives a restart of
  the watcher container.
- Deploy status: the child writes ``COMPOSER_STATUS_FILE`` throughout the run.
  If the child exits non-zero before publishing ``failed``, the watcher writes
  that terminal state itself so downstream maintenance cannot remain stuck.
"""

import base64
import binascii
import contextlib
import json
import os
import re
import subprocess
import sys
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import List, Optional, Tuple

from .agent_protocol import redact_text
from .failure_hints import public_text
from . import registry_login, request_files, safe_files, update_policy
from .registry import (
    DEFAULT_VERSION_LABEL,
    LOGIN_REQUIRED,
    NOT_FOUND,
    REASON_TEXT,
    remote_image_labels,
    tag_digest,
)
from .safe_files import read_stack_text
from .service_selection import join_service_list, parse_service_list
from .volume_files import for_children, reached, volume_of


DEFAULT_RELEASE_MANIFEST_LABEL = "org.dlux.project.release-manifest"
# The stack schema the image's project files were written for (the scaffold
# Dockerfile's LABEL). DjangoLux 1.17.1+ refuses a card update that needs more
# than the deployment has; the version gate refuses the deploy too.
STACK_SCHEMA_LABEL = "org.dlux.stack-schema"
# How often the watched images' local digests are polled between scheduled
# registry checks, so an update deployed elsewhere clears promptly.
LOCAL_DIGEST_PROBE_SECONDS = 30.0
# Registry and PyPI check cadence when neither --check-interval nor DjangoLux's
# published check policy says otherwise.
DEFAULT_CHECK_INTERVAL_SECONDS = 900.0
# DjangoLux 1.9.0+ publishes the administrator's interval here, and asks for an
# immediate check through the request file; both sit beside the package trigger.
CHECK_POLICY_FILENAME = "check-policy.json"
CHECK_REQUEST_FILENAME = "check-request.json"
_MAX_MANIFEST_LABEL_BYTES = 16384
_MAX_ENCODED_MANIFEST_LABEL_BYTES = 24576


def _release_manifest_from_label(value) -> Optional[dict]:
    """Normalize optional project release metadata from an image label.

    A missing, malformed, unsupported, or empty manifest is simply absent from
    availability output. The digest signal and optional version label remain
    independent.
    """
    if not isinstance(value, str) or not value.strip():
        return None
    encoded_value = value.strip()
    if len(encoded_value.encode("utf-8")) > _MAX_ENCODED_MANIFEST_LABEL_BYTES:
        return None
    if encoded_value.startswith("base64:"):
        payload = encoded_value.removeprefix("base64:").strip()
        if not payload:
            return None
        try:
            padding = "=" * (-len(payload) % 4)
            raw = base64.b64decode(
                payload + padding,
                altchars=b"-_",
                validate=True,
            )
            if len(raw) > _MAX_MANIFEST_LABEL_BYTES:
                return None
            encoded_value = raw.decode("utf-8")
        except (binascii.Error, UnicodeDecodeError, ValueError):
            return None
    elif len(encoded_value.encode("utf-8")) > _MAX_MANIFEST_LABEL_BYTES:
        return None
    try:
        source = json.loads(encoded_value)
    except (TypeError, ValueError):
        return None
    schema_version = source.get("schema_version", 1) if isinstance(source, dict) else None
    if (
        not isinstance(source, dict)
        or isinstance(schema_version, bool)
        or schema_version not in (1, "1")
    ):
        return None

    manifest = {"schema_version": 1}
    version = source.get("version")
    if isinstance(version, str) and version.strip():
        manifest["version"] = version.strip()[:64]
    baked_dlux_version = source.get("baked_dlux_version")
    if isinstance(baked_dlux_version, str) and baked_dlux_version.strip():
        manifest["baked_dlux_version"] = baked_dlux_version.strip()[:32]
    summary = source.get("summary")
    if isinstance(summary, str) and summary.strip():
        manifest["summary"] = summary.strip()[:1000]
    highlights = source.get("highlights")
    if isinstance(highlights, list):
        clean_highlights = []
        for item in highlights[:8]:
            if isinstance(item, str) and item.strip():
                clean_highlights.append(item.strip()[:160])
        if clean_highlights:
            manifest["highlights"] = clean_highlights
    release_url = source.get("release_url")
    if isinstance(release_url, str):
        release_url = release_url.strip()
        if release_url.startswith("https://"):
            manifest["release_url"] = release_url[:2048]
    return manifest if len(manifest) > 1 else None


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _docker_repo_digests(image: str) -> Optional[list]:
    """`docker image inspect`'s RepoDigests for `image` (honors DOCKER_HOST).

    None when the image is not present or Docker cannot say.
    """
    try:
        proc = subprocess.run(
            ["docker", "image", "inspect", image, "--format", "{{json .RepoDigests}}"],
            capture_output=True, text=True, timeout=20,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if proc.returncode != 0:
        return None
    try:
        digests = json.loads(proc.stdout.strip() or "[]")
    except ValueError:
        return None
    return digests if isinstance(digests, list) else None


def _repo_digests(image: str) -> Optional[list]:
    """RepoDigests of the local `image`: from the executor in an executor
    deployment (the agent has no Docker API), otherwise from Docker itself."""
    from . import executor_client

    if not executor_client.reads_via_executor():
        return _docker_repo_digests(image)
    try:
        digests = executor_client.read("image_digests", {"image": image}).get("repo_digests")
    except ValueError:
        return None
    return digests if isinstance(digests, list) else None


def _local_repo_digest(image: str) -> Optional[str]:
    """The digest the local image for `image` was pulled at (its RepoDigest).
    None if not present."""
    repo = str(image).split("@", 1)[0].rsplit(":", 1)[0]
    digests = _repo_digests(image)
    if not digests:
        return None
    for entry in digests:
        if isinstance(entry, str) and entry.startswith(f"{repo}@"):
            return entry.split("@", 1)[1]
    if isinstance(digests[0], str) and "@" in digests[0]:
        return digests[0].split("@", 1)[1]
    return None


def check_availability(images: List[str]) -> Tuple[bool, list]:
    """Compare each image's remote tag digest to its local pulled digest."""
    token = os.environ.get("COMPOSER_REGISTRY_TOKEN") or None
    version_label = os.environ.get("COMPOSER_VERSION_LABEL") or DEFAULT_VERSION_LABEL
    manifest_label = (
        os.environ.get("COMPOSER_RELEASE_MANIFEST_LABEL")
        or DEFAULT_RELEASE_MANIFEST_LABEL
    )
    results = []
    any_new = False
    for image in images:
        credentials = registry_login.credentials_for(image)
        remote, reason = tag_digest(image, token=token, credentials=credentials)
        local = _local_repo_digest(image)
        # A difference (or a remote we have never pulled) means an update exists.
        # An unreadable remote is "unknown" — never a false positive.
        new = bool(remote) and remote != local
        any_new = any_new or new
        entry = {
            "image": image,
            "remote_digest": remote,
            "local_digest": local,
            "update_available": new,
        }
        if remote is None and reason and not (
            reason in (LOGIN_REQUIRED, NOT_FOUND) and registry_login.is_bare_name(image)
        ):
            # Still "unknown"; the reason lets DjangoLux say why (a login the
            # registry needs, a refused one, an unreachable registry).
            entry["reason"] = reason
        # Best-effort image metadata. Version and project release manifest are
        # independently optional and share one config lookup. Metadata failure
        # never changes the digest-driven availability result.
        if new:
            try:
                labels = remote_image_labels(image, token=token, credentials=credentials) or {}
            except Exception:
                labels = {}
            version = str(labels.get(version_label) or "").strip()
            if version:
                entry["version"] = version
            manifest = _release_manifest_from_label(labels.get(manifest_label))
            if manifest:
                entry["manifest"] = manifest
            schema = str(labels.get(STACK_SCHEMA_LABEL) or "").strip()
            if schema.isdigit() and int(schema) > 0:
                entry["stack_schema"] = int(schema)
        results.append(entry)
    return any_new, results


def availability_payload(images: List[str]) -> dict:
    any_new, results = check_availability(images)
    return {"available": any_new, "checked_at": _now_iso(), "images": results}


def _write_availability_payload(path: str, payload: dict):
    safe_files.atomic_write_json(path, payload, sort_keys=False)


def write_availability(path: str, images: List[str]) -> dict:
    payload = availability_payload(images)
    try:
        _write_availability_payload(path, payload)
    except OSError:
        pass
    return payload


_COMPOSE_INTERPOLATION = re.compile(
    r"\$\{([A-Za-z_][A-Za-z0-9_]*)(?::?-([^}]*))?\}"
)


def _resolve_compose_value(value: str) -> str:
    """Resolve compose-style ${VAR}/${VAR:-default} interpolation against the
    environment; an unresolvable reference yields "" (never a literal '$')."""

    def substitute(match):
        return os.environ.get(match.group(1)) or (match.group(2) or "")

    resolved = _COMPOSE_INTERPOLATION.sub(substitute, str(value or "").strip())
    return "" if "$" in resolved else resolved.strip()


def _compose_check_images(compose_file: str = "") -> List[str]:
    """Discover the deployment's watched images from its own Compose file: the
    resident agent/updater/executor block records them as --check-image command
    entries and the WEB_IMAGE environment value."""
    candidates = [compose_file] if compose_file else ["compose.yml", "docker-compose.yml"]
    contents = ""
    for candidate in candidates:
        path = Path(candidate)
        if path.is_file():
            try:
                contents = read_stack_text(path)
            except OSError:
                return []
            break
    if not contents:
        return []
    from .agent_installer import _block_bodies, _environment_value

    images = []
    bodies = _block_bodies(contents)
    for service in ("composer-agent", "composer-executor", "composer-updater"):
        body = bodies.get(service, "")
        if not body:
            continue
        images.extend(
            re.findall(
                r'(?m)^\s*-\s*--check-image\s*\n\s*-\s*"?([^\s"]+)"?\s*$', body
            )
        )
        web_image = _environment_value(body, "WEB_IMAGE")
        if web_image:
            images.append(web_image)
    return [image for image in map(_resolve_compose_value, images) if image]


def _check_update_images(args) -> List[str]:
    images = list(getattr(args, "image", None) or [])
    if not images:
        fallback = (
            os.environ.get("COMPOSER_CHECK_IMAGE")
            or os.environ.get("WEB_IMAGE")
            or ""
        )
        if fallback.strip():
            images = [fallback.strip()]
    if not images:
        images = _compose_check_images(getattr(args, "file", None) or "")
    unique = []
    for image in images:
        image = str(image or "").strip()
        if image and image not in unique:
            unique.append(image)
    return unique


def run_agent_check(args) -> int:
    from .agent_check_publication import deployment_publication

    try:
        publication = deployment_publication(args)
    except (RuntimeError, ValueError) as exc:
        print(f"✖ agent check: {exc}", file=sys.stderr)
        return 1
    images = publication.images if publication else _check_update_images(args)
    if not images:
        print(
            "✖ agent check: no image to check. Provide an IMAGE, set "
            "COMPOSER_CHECK_IMAGE or WEB_IMAGE, or run from a deployment "
            "whose compose file defines the composer agent.",
            file=sys.stderr,
        )
        return 2
    pinned = [image for image in images if "@" in image]
    if pinned:
        print(
            "✖ agent check requires mutable tag references, not digest-pinned "
            f"references: {', '.join(pinned)}",
            file=sys.stderr,
        )
        return 2

    payload = availability_payload(images)
    output_path = getattr(args, "availability_file", None)
    publish_error = None
    try:
        if output_path:
            _write_availability_payload(output_path, payload)
        elif publication:
            publication.publish(payload)
    except (OSError, RuntimeError) as exc:
        publish_error = exc
        print(f"✖ agent check could not publish availability: {exc}", file=sys.stderr)

    if getattr(args, "json", False):
        print(json.dumps(payload, separators=(",", ":"), sort_keys=True))
    else:
        for entry in payload["images"]:
            image = entry["image"]
            remote = entry["remote_digest"]
            local = entry["local_digest"]
            if not remote:
                why = REASON_TEXT.get(entry.get("reason", ""), "")
                print(
                    f"? {image}: registry digest unavailable"
                    f"{': ' + why if why else ''} (local: {local or 'missing'})"
                )
            elif entry["update_available"]:
                version = f" · version {entry['version']}" if entry.get("version") else ""
                print(
                    f"↑ {image}: update available"
                    f" ({local or 'not pulled'} → {remote}){version}"
                )
            else:
                print(f"✓ {image}: current ({remote})")

    return 1 if publish_error or any(not entry["remote_digest"] for entry in payload["images"]) else 0


def read_trigger(trigger: Path) -> Tuple[Optional[str], dict]:
    """``(token, request)`` from one hardened read of a trigger, or ``(None, {})``.

    A JSON object's ``token`` is the token; any other regular file stands for
    its modification time. A FIFO, symlink or oversized entry is refused
    (``request_files``), so a planted one can never block the loop.
    """
    got = request_files.read_bytes(trigger)
    if got is None:
        return None, {}
    data, info = got
    value = request_files.parse_json(data)
    value = value if isinstance(value, dict) else {}
    return request_files.document_token(value) or f"mtime:{info.st_mtime_ns}", value


def _read_request_token(trigger: Path) -> Optional[str]:
    return read_trigger(trigger)[0]


def read_request(trigger: Path) -> dict:
    return read_trigger(trigger)[1]


def _read_ack(ack: Path) -> dict:
    return request_files.read_object(ack)


def _read_ack_token(ack: Path) -> Optional[str]:
    token = str(_read_ack(ack).get("token") or "").strip()
    return token or None


def _read_check_policy_seconds(path: Path) -> Optional[float]:
    """The interval DjangoLux published, or None when absent or unusable."""
    data = request_files.read_json(path)
    if not isinstance(data, dict) or data.get("schema_version") != 1:
        return None
    seconds = data.get("interval_seconds")
    if type(seconds) is not int or not 0 < seconds <= threading.TIMEOUT_MAX:
        return None
    return float(seconds)


def _write_ack(ack: Path, token: str, exit_code: int, operation_id: str = "",
               recent: Optional[request_files.RecentTokens] = None):
    payload = {
        "token": token,
        "exit_code": exit_code,
        "finished_at": datetime.now(timezone.utc).isoformat(),
    }
    if operation_id:
        payload["operation_id"] = operation_id
    if recent is not None:
        payload["recent_tokens"] = recent.persisted()
    try:
        safe_files.atomic_write_json(ack, payload, sort_keys=False)
    except OSError:
        pass


#: How far ahead of this clock a status file's mtime may be and still count as "written since".
FUTURE_MTIME_SLACK = 5.0


def _describes_request(record: dict, token: str, operation_id: str, written, since) -> bool:
    """Is ``record`` about this request rather than an earlier run?

    It is when it names the request (the child's ``request_token``, or the
    ``run_token`` of the DjangoLux run that wrote the request) or its operation.
    A record naming none of them counts when it was written after the request
    began, since a package child publishes its result without a token; one that
    names another operation, or whose mtime is in the future (clock skew, a
    restored file: R2-074), never does.
    """
    recorded_operation = str(record.get("operation_id") or "")
    if token and token in {str(record.get("request_token") or ""), str(record.get("run_token") or "")}:
        return True
    if operation_id and recorded_operation == operation_id:
        return True
    if operation_id and recorded_operation:
        return False
    if since is None or written is None or written > time.time() + FUTURE_MTIME_SLACK:
        return False
    return written >= since


def _publish_terminal_failure(
    status_file: str,
    token: str,
    exit_code: int,
    error: str = "",
    operation_id: str = "",
    since: Optional[float] = None,
) -> str:
    """Guarantee a terminal deploy status after a failed child process; returns the reason it gives.

    The record describes this request only. What the file already says is kept
    when it is about this request (a detailed error the child published, the
    DjangoLux run that handed it over); a record from an earlier run is replaced,
    never merged. ``since`` is when the request began (``time.time()``). The
    request token also lets consumers reject a terminal record from an older
    update.
    """
    target = Path(status_file)
    got = request_files.read_bytes(target, safe_files.MAX_DOCUMENT_BYTES * 4)
    current = request_files.parse_json(got[0]) if got else None
    if isinstance(current, dict):
        written = got[1].st_mtime
    else:
        current, written = {}, None
    if current and not _describes_request(current, token, operation_id, written, since):
        current = {}

    detail = request_files.writable(error).strip()
    if not detail and current.get("status") in ("failed", "rolled_back"):
        detail = request_files.writable(current.get("error")).strip()
    if not detail:
        detail = f"Composer update process exited with status {exit_code}."

    payload = {
        **current,
        "status": "failed",
        "updated_at": _now_iso(),
        "error": public_text(redact_text(detail))[:4000],
        "request_token": token,
        "exit_code": int(exit_code),
    }
    if operation_id:
        payload["operation_id"] = operation_id
    try:
        safe_files.atomic_write_json(target, payload, sort_keys=False)
    except OSError:
        pass
    return detail


def _append_terminal_failure(log_file: Optional[str], error: str):
    """Like the status file, this log is served to anyone."""
    if not log_file:
        return
    with contextlib.suppress(OSError), reached(Path(log_file).parent):
        pass  # A missing folder is made.
    request_files.append_log(log_file, f"\nUpdate failed: {public_text(redact_text(error))}\n")


class WatchRuntime:
    def __init__(self, args):
        self.args = args
        self.trigger = Path(args.trigger_file)
        self.ack = Path(f"{self.trigger}.ack")
        # Inline DjangoLux package updates use their own trigger beside the image
        # one, so an image deploy and a package swap can never be confused for
        # each other — they have different blast radii.
        package_trigger = getattr(args, "package_trigger_file", None)
        self.package_trigger = Path(
            package_trigger or self.trigger.with_name("package-update-request.json")
        )
        self.package_ack = Path(f"{self.package_trigger}.ack")
        self.interval = max(2.0, float(args.interval))
        self.child = [sys.executable, "-m", "composer", "update"]
        if args.dev:
            self.child.append("-d")
        if args.file:
            self.child.extend(["-f", args.file])
        self.env = os.environ.copy()
        # The secrets file's values reach this container; a post-deploy check
        # is the operator's run, never the resident updater's.
        self.env.pop("COMPOSER_POST_CHECK", None)
        if args.status_file:
            self.env["COMPOSER_STATUS_FILE"] = args.status_file
        excluded = parse_service_list(self.env.get("COMPOSER_EXCLUDE_SERVICES"))
        self_service_raw = self.env.get("COMPOSER_WATCH_SELF_SERVICE")
        self_services = (
            ["composer-updater", "composer-agent"]
            if self_service_raw is None
            else parse_service_list(self_service_raw)
        )
        for service in self_services:
            if service not in excluded:
                excluded.append(service)
        if excluded:
            self.env["COMPOSER_EXCLUDE_SERVICES"] = join_service_list(excluded)
        self.log_file = getattr(args, "log_file", None)
        if not self.log_file and args.status_file:
            self.log_file = str(Path(args.status_file).with_name("deploy-log.txt"))
        if self.log_file:
            self.env["COMPOSER_LOG_FILE"] = self.log_file
        self.check_images = list(getattr(args, "check_image", None) or [])
        self.availability_file = getattr(args, "availability_file", None)
        self.check_interval = max(
            60.0,
            float(getattr(args, "check_interval", DEFAULT_CHECK_INTERVAL_SECONDS)
                  or DEFAULT_CHECK_INTERVAL_SECONDS),
        )
        self.base_check_interval = self.check_interval
        self.availability_enabled = bool(self.check_images and self.availability_file)
        self.next_check = 0.0
        self.local_digests: dict = {}
        self.local_probe_interval = LOCAL_DIGEST_PROBE_SECONDS
        self.next_local_probe = 0.0
        image_ack = _read_ack(self.ack)
        package_ack = _read_ack(self.package_ack)
        self.last_token = str(image_ack.get("token") or "").strip() or None
        self.last_package_token = str(package_ack.get("token") or "").strip() or None
        # Every recent token, not just the last: a replayed older request runs once.
        self.seen_tokens = request_files.RecentTokens.from_ack(image_ack)
        self.seen_package_tokens = request_files.RecentTokens.from_ack(package_ack)
        # DjangoLux 1.8.0 stopped reaching PyPI from inside the container and
        # reads what we publish instead. Without this, its update tile would sit
        # at "unknown" forever. Same cadence as the image check.
        self.package_availability_file = self.package_trigger.with_name(
            "package-available.json"
        )
        self.next_package_check = 0.0
        self.package_channel = None
        self.wheel_memory = None
        self.check_policy_file = self.package_trigger.with_name(CHECK_POLICY_FILENAME)
        self.check_request = self.package_trigger.with_name(CHECK_REQUEST_FILENAME)
        self.check_request_ack = Path(f"{self.check_request}.ack")
        check_ack = _read_ack(self.check_request_ack)
        self.last_check_request_token = str(check_ack.get("token") or "").strip() or None
        self.seen_check_tokens = request_files.RecentTokens.from_ack(check_ack)
        self._ops_responder = None
        self._ops_thread: Optional[threading.Thread] = None
        # Operations run beside the loop; an update and an operation never overlap.
        self.work_lock = threading.RLock()
        self.ops_in_background = not getattr(args, "once", False)
        # The triggers live in <runtime root>/state/, and staging a wheel needs
        # the root itself (downloads/ sits beside state/).
        self.runtime_root = self.package_trigger.parent.parent
        volume_of(self.package_trigger.parent)
        self.env.update(for_children(self.package_trigger.parent))

    def apply_check_policy(self):
        """Follow the interval DjangoLux publishes; --check-interval is the fallback.

        A shorter interval takes effect now rather than after the check already
        scheduled under the old one.
        """
        published = _read_check_policy_seconds(self.check_policy_file)
        interval = max(60.0, published) if published else self.base_check_interval
        if interval == self.check_interval:
            return
        self.check_interval = interval
        latest = time.monotonic() + interval
        self.next_check = min(self.next_check, latest)
        self.next_package_check = min(self.next_package_check, latest)

    def maybe_answer_check_request(self):
        """Re-check images and packages now when DjangoLux asks, then acknowledge."""
        token = request_files.document_token(request_files.read_object(self.check_request))
        if not token or token in self.seen_check_tokens:
            return
        self.maybe_check_availability(force=True)
        # Somebody asked: download and verify again, also when nothing changed.
        self.wheel_memory = None
        self.maybe_check_package_availability(force=True)
        self.seen_check_tokens.add(token)
        _write_ack(self.check_request_ack, token, 0, recent=self.seen_check_tokens)
        self.last_check_request_token = token

    def maybe_answer_ops_request(self):
        """Start one DjangoLux Operations request, if a new one is waiting.

        It runs beside the loop: an operation can wait minutes on the executor
        (paused, or a slow `docker compose`), and check requests, the relay and
        availability keep answering meanwhile. One operation runs at a time,
        and an update waits for it (``work_lock``).
        """
        if not self.package_trigger.parent.is_dir():
            return
        if self._ops_thread is not None and self._ops_thread.is_alive():
            return
        if self._ops_responder is None:
            from .ops import OpsResponder

            self._ops_responder = OpsResponder(self)
        if not self.ops_in_background:
            self._answer_ops()
            return
        if self._ops_responder.pending() is None:
            return
        self._ops_thread = threading.Thread(target=self._answer_ops, name="composer-ops", daemon=True)
        self._ops_thread.start()

    def _answer_ops(self):
        with self.work_lock:
            try:
                self._ops_responder.answer()
            except Exception as exc:
                # An operation must never take the watch loop down with it.
                print(f"⚠ operations request failed: {redact_text(exc)}", flush=True)

    def maybe_check_availability(self, force=False):
        if not self.availability_enabled:
            return
        due = force or time.monotonic() >= self.next_check
        if not due:
            due = self.local_image_changed()
        if due:
            payload = write_availability(self.availability_file, self.check_images)
            self.record_local_digests(payload)
            self.next_check = time.monotonic() + self.check_interval

    def maybe_check_package_availability(self, force=False):
        """Publish what DjangoLux release is installable, on the check cadence.

        Failures are published as reports (see `build_availability_payload`), so
        the only reason to skip is a volume that is not there — a stack whose
        DjangoLux does not use the runtime volume at all.
        """
        from .dlux_channel import read_policy

        state_dir = self.package_trigger.parent
        if not state_dir.is_dir():
            return
        # An opt-in or opt-out must not wait out the interval: the report on
        # disk was resolved for the previous channel.
        channel = read_policy(state_dir)[0]
        due = force or channel != self.package_channel or time.monotonic() >= self.next_package_check
        if not due:
            return
        self.next_package_check = time.monotonic() + self.check_interval
        self.package_channel = channel
        try:
            from .dlux_package_cli import build_availability_payload, resident_baked_probe, write_availability
            from .dlux_release_source import WheelMemory

            if self.wheel_memory is None:
                self.wheel_memory = WheelMemory()
            payload = build_availability_payload(
                state_dir=state_dir, baked=resident_baked_probe(), memory=self.wheel_memory,
            )
            write_availability(None, payload, self.package_availability_file)
        except Exception as exc:
            # Publication is best-effort; it must never take the watch loop down.
            print(f"⚠ package availability check failed: {redact_text(exc)}", flush=True)

    def record_local_digests(self, payload: Optional[dict]):
        for entry in (payload or {}).get("images") or []:
            image = entry.get("image")
            digest = entry.get("local_digest")
            if image and digest:
                self.local_digests[image] = digest

    def local_image_changed(self) -> bool:
        """Did a watched image move under us since the last availability check?

        An update deployed by anything other than this loop — the deployer CLI
        (`composer update` from the project root), the executor in the hardened
        topology, a manual `docker compose pull` — leaves the published document
        advertising an update that is already installed until the next scheduled
        check (15 minutes by default). Polling the local digest turns that into a
        few seconds. An unreadable digest is *unknown*, never a change: a
        transient Docker error must not trigger a re-publish.
        """
        now = time.monotonic()
        if now < self.next_local_probe:
            return False
        self.next_local_probe = now + self.local_probe_interval
        for image in self.check_images:
            known = self.local_digests.get(image)
            if not known:
                continue
            current = _local_repo_digest(image)
            if current and current != known:
                return True
        return False

    def pending_request(self):
        token, value = read_trigger(self.trigger)
        if not token or token == self.last_token or token in self.seen_tokens:
            return None
        value["token"] = token
        return value

    def pending_package_request(self):
        token, value = read_trigger(self.package_trigger)
        if not token or token == self.last_package_token or token in self.seen_package_tokens:
            return None
        value["token"] = token
        return value

    def run_package_child(self, mode: str, version: str, token: str, operation_id: str):
        """The local update: this process has both the network and Docker.

        Returns ``(exit_code, launch_error)``. `composer agent watch` and the agent-only
        topology use this; the hardened topology substitutes a runner that stages
        here and swaps in the executor (see `AgentRuntime`).
        """
        action = "rollback" if mode == "rollback" else "update"
        child = [sys.executable, "-m", "composer", "dlux", action]
        if version:
            child.extend(["--version", version])
        if self.args.dev:
            child.append("-d")
        if self.args.file:
            child.extend(["-f", self.args.file])
        if self.args.status_file:
            child.extend(["--status-file", self.args.status_file])
        child_env = self.env.copy()
        child_env["COMPOSER_REQUEST_TOKEN"] = token
        if operation_id:
            child_env["COMPOSER_OPERATION_ID"] = operation_id
        try:
            return subprocess.run(child, env=child_env).returncode, ""
        except (OSError, subprocess.SubprocessError) as exc:
            return 127, f"Composer dlux {action} process could not start: {exc}"

    def process_package(self, request: dict, runner=None) -> int:
        """Run an inline DjangoLux update for a request DjangoLux wrote.

        Mirrors `process()`: run the update, ack the token whatever happens, and
        never let an unreadable request wedge the loop. The runner owns the
        rollback decision — see composer/dlux_package_update.py.
        """
        with self.work_lock:
            return self._process_package(request, runner)

    def _process_package(self, request: dict, runner=None) -> int:
        token = str(request["token"])
        operation_id = str(request.get("operation_id") or "").strip()
        payload = request.get("payload") if isinstance(request.get("payload"), dict) else {}
        mode = str(payload.get("mode") or request.get("mode") or "apply").strip().lower()
        if mode not in {"apply", "rollback"}:
            mode = "apply"
        version = str(payload.get("target_version") or request.get("target_version") or "").strip()

        label = f"{mode} {version}".strip()
        started = time.time()
        run = runner or self.run_package_child
        try:
            print(f"⟳ dlux package update {token} — {label}", flush=True)
            if mode == "apply" and not update_policy.allows(update_policy.INLINE_UPDATE):
                exit_code = update_policy.REFUSED_EXIT
                launch_error = update_policy.refusal(update_policy.INLINE_UPDATE)
            else:
                exit_code, launch_error = run(mode, version, token, operation_id)
        except Exception as exc:  # noqa: BLE001 - whatever the run does, the request is acknowledged
            exit_code, launch_error = 1, f"Composer dlux {mode} could not run: {exc}"
        launch_error = request_files.writable(launch_error)
        if exit_code != 0:
            fallback = launch_error or (
                f"Composer dlux {mode} exited with status {exit_code}."
            )
            if launch_error:
                print(f"✖ {redact_text(launch_error)}", flush=True)
            if self.args.status_file:
                fallback = _publish_terminal_failure(
                    self.args.status_file, token, exit_code,
                    error=launch_error, operation_id=operation_id, since=started,
                )
            _append_terminal_failure(self.log_file, fallback)
        self.seen_package_tokens.add(token)
        _write_ack(self.package_ack, token, exit_code, operation_id=operation_id,
                   recent=self.seen_package_tokens)
        self.last_package_token = token
        # exit 3 is the orchestrator's "needs a human" signal; keep it distinct
        # in the log so an operator is not told a broken deployment is "failed".
        state = "ready" if exit_code == 0 else (
            "NEEDS ATTENTION (rollback unhealthy)" if exit_code == 3 else f"failed (exit {exit_code})"
        )
        print(f"✔ dlux package update {token} → {state}", flush=True)
        # Re-publish immediately: after a successful swap the previous report
        # still advertises the version just installed.
        self.maybe_check_package_availability(force=True)
        return exit_code

    def read_package_ack(self) -> dict:
        """The inline package update's completion ack, or {}. Reads only."""
        return _read_ack(self.package_ack)

    def read_ack(self) -> dict:
        """Return the last completion ack ({token, exit_code, operation_id}) or {}.

        Reads only — the agent uses this to observe an update the executor
        performed, so it can report completion without holding Docker authority.
        """
        return _read_ack(self.ack)

    def process(self, request: dict) -> int:
        with self.work_lock:
            return self._process(request)

    def _process(self, request: dict) -> int:
        token = str(request["token"])
        operation_id = str(request.get("operation_id") or "").strip()
        started = time.time()
        print(f"⟳ update request {token} — running `composer update`", flush=True)
        if self.log_file and not request_files.is_device(self.log_file):
            try:
                # Replaced, not truncated in place: a planted link is not followed.
                safe_files.atomic_write_text(self.log_file, "")
            except OSError:
                pass
        child_env = self.env.copy()
        child_env["COMPOSER_REQUEST_TOKEN"] = token
        if operation_id:
            child_env["COMPOSER_OPERATION_ID"] = operation_id
        launch_error = ""
        if not update_policy.allows(update_policy.IMAGE_UPDATE):
            # Answered like a failed run, so DjangoLux leaves maintenance and says why.
            exit_code = update_policy.REFUSED_EXIT
            launch_error = update_policy.refusal(update_policy.IMAGE_UPDATE)
            print(f"✖ {launch_error}", flush=True)
        else:
            try:
                exit_code = subprocess.run(self.child, env=child_env).returncode
            except (OSError, subprocess.SubprocessError, ValueError) as exc:
                exit_code = 127
                launch_error = f"Composer update process could not start: {exc}"
        if exit_code != 0:
            fallback_error = launch_error or f"Composer update process exited with status {exit_code}."
            if self.args.status_file:
                _publish_terminal_failure(
                    self.args.status_file,
                    token,
                    exit_code,
                    error=launch_error,
                    operation_id=operation_id,
                    since=started,
                )
            _append_terminal_failure(self.log_file, fallback_error)
        self.seen_tokens.add(token)
        _write_ack(self.ack, token, exit_code, operation_id=operation_id, recent=self.seen_tokens)
        self.last_token = token
        result = "ready" if exit_code == 0 else f"failed (exit {exit_code})"
        print(f"✔ update {token} → {result}", flush=True)
        self.maybe_check_availability(force=True)
        return exit_code


def run_watch(args) -> int:
    from .app_permissions import SHARED_UMASK

    os.umask(SHARED_UMASK)
    runtime = WatchRuntime(args)
    print(
        f"👀 composer agent watch — trigger={runtime.trigger} interval={runtime.interval:g}s"
        + (
            f" · availability check every {runtime.check_interval:g}s for "
            f"{', '.join(runtime.check_images)}"
            if runtime.availability_enabled
            else ""
        ),
        flush=True,
    )

    while True:
        runtime.apply_check_policy()
        runtime.maybe_answer_check_request()
        runtime.maybe_answer_ops_request()
        runtime.maybe_check_availability()
        runtime.maybe_check_package_availability()
        request = runtime.pending_request()
        if request:
            exit_code = runtime.process(request)
            if args.once:
                return exit_code
        package_request = runtime.pending_package_request()
        if package_request:
            exit_code = runtime.process_package(package_request)
            if args.once:
                return exit_code
        elif args.once:
            return 0
        time.sleep(runtime.interval)
