"""The request spool on the runtime volume: publishing the key and capabilities, answering each request once, rate limits and the sweep of old files."""

from __future__ import annotations

import contextlib
import hashlib
import json
import os
import stat
import time
import uuid
from collections import deque
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Dict, Optional

from .. import request_files
from ..agent_protocol import redact_text
from ..app_permissions import SHARED_FILE_MODE
from ..volume_files import log_refusal, own_folder, reached, replace_file, volume_of
from .catalog import build_catalog, Catalog
from .declarations import MAX_RESPONSE_BYTES, Operation, SCHEMA_VERSION
from .outbound_call import perform, RelayFailure
from .sealed_secrets import _now, ALGORITHM, KeyStore

MAX_REQUEST_BYTES = 64 * 1024
#: The most characters JSON writes for one byte of an answer. An Arabic letter, two bytes, takes six, and a byte that is no text takes six too.
JSON_GROWTH = 6
RESULT_OVERHEAD = 64 * 1024
MAX_REQUEST_LIFETIME = timedelta(seconds=120)
#: How far ahead of the agent's clock a sender's ``created_at`` may be.
MAX_CLOCK_SKEW = timedelta(seconds=30)
RESULT_RETENTION = 300
PROCESSED_RETENTION = 3600
MAX_PENDING = 64
PER_TICK = 8
PUBLISH_INTERVAL = 60.0


def _aware(value: Any) -> datetime:
    try:
        moment = datetime.fromisoformat(str(value))
    except ValueError:
        raise RelayFailure("invalid", "timestamps must be ISO 8601") from None
    if moment.tzinfo is None:
        raise RelayFailure("invalid", "timestamps must carry a time zone")
    return moment


def _as_json(payload: Dict[str, Any]) -> bytes:
    return (json.dumps(payload, sort_keys=True) + "\n").encode("utf-8")


def _write_json(folder: int, name: str, payload: Dict[str, Any]) -> None:
    replace_file(folder, name, _as_json(payload), mode=SHARED_FILE_MODE)


def result_limit(max_bytes: int) -> int:
    """The largest result file DjangoLux, from 1.17.0 on, reads for an operation whose answer may have ``max_bytes``: its ``relay._result_limit``."""
    return max_bytes * JSON_GROWTH + RESULT_OVERHEAD


class RelayResponder:
    """Answers relay requests from the runtime volume. ``answer()`` never raises."""

    def __init__(
        self,
        state_dir: Path,
        agent_state_dir: Path,
        relay_dir: Optional[Path],
        *,
        composer_version: str = "",
        perform_call: Callable[..., Dict[str, Any]] = perform,
        clock: Callable[[], float] = time.time,
        monotonic: Callable[[], float] = time.monotonic,
    ):
        self.root = Path(state_dir) / "relay"
        volume_of(state_dir)
        #: The spool folders by name, open while one round is answered.
        self._at: Dict[str, int] = {}
        self.relay_dir = Path(relay_dir) if relay_dir else None
        self.keys = KeyStore(Path(agent_state_dir) / "relay-keys.json")
        self.composer_version = composer_version
        self._perform = perform_call
        self._clock = clock
        self._monotonic = monotonic
        self._calls: Dict[str, deque] = {}
        self.stats: Dict[str, Dict[str, Any]] = {}
        self.catalog = Catalog()
        self._published_signature = None
        self._next_publish = 0.0

    # paths
    @property
    def requests(self) -> Path:
        return self.root / "requests"

    @property
    def results(self) -> Path:
        return self.root / "results"

    @property
    def processed(self) -> Path:
        return self.root / "processed"

    def answer(self) -> int:
        try:
            return self._answer()
        except Exception as exc:  # noqa: BLE001 - the watch loop must survive a relay fault
            # The class only: an exception's text can carry a request URL, and a
            # query-string key is not something the redactor can recognise.
            print(f"⚠ relay failed: {type(exc).__name__}", flush=True)
            return 0

    def _answer(self) -> int:
        with reached(self.root) as root, contextlib.ExitStack() as opened:
            self._at = {}
            for name in ("requests", "results", "processed"):
                self._at[name] = own_folder(name, root, where=self.root / name, write=name == "results")
                opened.callback(os.close, self._at[name])
            return self._answer_in(root)

    def _answer_in(self, root: int) -> int:
        self.catalog = build_catalog(self.relay_dir)
        self._publish(root)
        pending = []
        for name in os.listdir(self._at["requests"]):
            if not name.endswith(".json"):
                continue
            try:
                info = os.stat(name, dir_fd=self._at["requests"], follow_symlinks=False)
            except OSError:
                continue
            if not stat.S_ISREG(info.st_mode):
                # A link (dangling or not), FIFO or directory is never opened.
                log_refusal(self.requests / name, "it is not a regular file", False)
                self._archive(name)
                continue
            pending.append((info.st_mtime, name))
        handled = 0
        for index, (_mtime, name) in enumerate(sorted(pending)):
            if index < PER_TICK:
                self._process(name)
            elif index >= MAX_PENDING:
                self._reject(name, "limit", "too many requests are waiting")
            else:
                continue
            handled += 1
        self._sweep()
        return handled

    def _publish(self, root: int) -> None:
        due = self._monotonic() >= self._next_publish
        if not due and self.catalog.signature == self._published_signature:
            return
        _write_json(root, "public-key.json", self.keys.public_document())
        _write_json(root, "capabilities.json", {
            "schema_version": SCHEMA_VERSION,
            "composer": self.composer_version,
            "algorithm": ALGORITHM,
            "key_id": self.keys.current_id,
            "operations": {name: op.describe() for name, op in sorted(self.catalog.operations.items())},
            "unapproved": sorted(self.catalog.unapproved),
            "problems": self.catalog.problems,
            "updated_at": _now(),
        })
        _write_json(root, "stats.json", {"schema_version": SCHEMA_VERSION, "operations": self.stats, "updated_at": _now()})
        self._published_signature = self.catalog.signature
        self._next_publish = self._monotonic() + PUBLISH_INTERVAL

    def _write_result(self, operation_id: str, digest: str, status: str, max_bytes: int = MAX_RESPONSE_BYTES, **fields: Any) -> None:
        payload = {
            "schema_version": SCHEMA_VERSION, "operation_id": operation_id, "request_digest": digest,
            "status": status, "completed_at": _now(), **fields,
        }
        if len(_as_json(payload)) > result_limit(max_bytes):
            payload = {**{k: payload[k] for k in ("schema_version", "operation_id", "request_digest", "completed_at")},
                       "status": "error", "error": "response", "detail": "the answer is too large to return"}
        _write_json(self._at["results"], f"{operation_id}.json", payload)

    def _archive(self, name: str) -> None:
        requests = self._at["requests"]
        try:
            os.rename(name, name, src_dir_fd=requests, dst_dir_fd=self._at["processed"])
        except OSError:
            with contextlib.suppress(OSError):
                os.unlink(name, dir_fd=requests)

    def _reject(self, name: str, code: str, detail: str) -> None:
        stem = Path(name).stem
        try:
            uuid.UUID(stem)
            self._write_result(str(uuid.UUID(stem)), "", "rejected", error=code, detail=detail)
        except ValueError:
            pass
        self._archive(name)

    def _count(self, name: str, ok: bool, size: int = 0) -> None:
        entry = self.stats.setdefault(name, {"calls": 0, "ok": 0, "errors": 0, "bytes": 0, "last_at": ""})
        entry["calls"] += 1
        entry["ok" if ok else "errors"] += 1
        entry["bytes"] += size
        entry["last_at"] = _now()

    def _rate_ok(self, operation: Operation) -> bool:
        window = self._calls.setdefault(operation.name, deque())
        now = self._monotonic()
        while window and now - window[0] > 60:
            window.popleft()
        if len(window) >= operation.per_minute:
            return False
        window.append(now)
        return True

    def _process(self, filename: str) -> None:
        got = request_files.read_in(self._at["requests"], filename, MAX_REQUEST_BYTES, aside=False, where=self.requests / filename)
        if got is None and not self._is_regular(filename):
            self._archive(filename)
            return
        raw = got[0] if got else b""
        digest = hashlib.sha256(raw).hexdigest()
        try:
            operation_id = str(uuid.UUID(Path(filename).stem))
        except ValueError:
            self._archive(filename)
            return
        name = ""
        try:
            request = json.loads(raw.decode("utf-8")) if raw else None
            if (not isinstance(request, dict) or request.get("schema_version") != SCHEMA_VERSION
                    or request.get("operation_id") != operation_id):
                raise RelayFailure("invalid", "the request is malformed")
            name = str(request.get("op") or "")
            operation = self.catalog.operations.get(name)
            if operation is None:
                raise RelayFailure("unsupported", "no such operation is available")
            expires = _aware(request.get("expires_at"))
            created = _aware(request.get("created_at"))
            now = datetime.fromtimestamp(self._clock(), timezone.utc)
            if expires <= now:
                raise RelayFailure("expired", "the request expired before it was answered")
            # Bounded by this agent's clock, not only the sender's own stamps.
            if created > now + MAX_CLOCK_SKEW:
                raise RelayFailure("invalid", "the request was created in the future")
            if expires - created > MAX_REQUEST_LIFETIME or expires > now + MAX_REQUEST_LIFETIME + MAX_CLOCK_SKEW:
                raise RelayFailure("invalid", "the request lifetime is too long")
            params = request.get("params", {})
            if not isinstance(params, dict):
                raise RelayFailure("invalid", "params must be an object")
            secret = None
            if request.get("sealed") is not None:
                if not operation.auth:
                    raise RelayFailure("invalid", "this operation takes no secret")
                try:
                    secret = self.keys.open(request["sealed"], operation_id, name)
                except (ValueError, KeyError, TypeError):
                    raise RelayFailure("credentials", "the sealed secret could not be opened") from None
            if not self._rate_ok(operation):
                raise RelayFailure("limit", "this operation is being called too often")
            outcome = self._perform(operation, params, secret)
        except RelayFailure as failure:
            if name in self.catalog.operations:
                self._count(name, False)
            status = "rejected" if failure.code in {"invalid", "unsupported", "expired", "limit"} else "error"
            self._write_result(operation_id, digest, status, error=failure.code, detail=redact_text(failure.detail)[:300])
        except Exception as exc:  # noqa: BLE001 - one bad request must not stop the rest
            print(f"⚠ relay request {operation_id} failed: {type(exc).__name__}", flush=True)
            self._write_result(operation_id, digest, "error", error="provider", detail="the call could not be completed")
        else:
            self._count(operation.name, True, outcome.get("bytes", 0))
            self._write_result(operation_id, digest, "ok", operation.max_bytes, **outcome)
        self._archive(filename)

    def _is_regular(self, name: str) -> bool:
        try:
            return stat.S_ISREG(os.stat(name, dir_fd=self._at["requests"], follow_symlinks=False).st_mode)
        except OSError:
            return False

    def _sweep(self) -> None:
        now = self._clock()
        for folder, keep in ((self._at["results"], RESULT_RETENTION), (self._at["processed"], PROCESSED_RETENTION)):
            for name in os.listdir(folder):
                with contextlib.suppress(OSError):
                    if name.endswith(".json") and now - os.stat(name, dir_fd=folder, follow_symlinks=False).st_mtime > keep:
                        os.unlink(name, dir_fd=folder)
