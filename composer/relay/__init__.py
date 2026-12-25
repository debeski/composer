"""The egress relay: the agent makes the outbound calls, nothing else does.

In a generated stack only ``composer-agent`` can reach the internet. The
application services ask it, over the runtime volume, to perform a *named
operation*. ``worker`` (stack schema 5) and ``celery`` mount the volume
read-write, so they write requests; ``web`` mounts it read-only:

    worker, celery -> state/relay/requests/<uuid>.json
    agent          -> state/relay/results/<uuid>.json   (web, worker and celery read it)

The request names an operation and its parameters. It never carries a URL, a
header or a command, so a compromised application can only ask for what an
operation already allows. Operations come from two places: the ones Composer
ships (``BUILTIN_OPERATIONS``) and the ones a project declares in
``relay/operations.json`` in its own directory. The agent already mounts the
project directory read-only and the application services do not, so application
code cannot widen its own network access; and a declared operation runs only
while ``relay/operations.lock`` pins its exact digest (``composer relay approve``).

Secrets (an API key, a token) are sealed by DjangoLux to a public key only this
agent holds. The volume never carries one in the clear.

Every call is bounded: https to one pinned host on 443, verified TLS, no
redirects, an address check after resolving (no loopback, private, link-local or
metadata address), a response size cap, a content-type allowlist, a timeout, a
rate limit, and a request expiry. See ``docs/relay.md``.
"""

from .builtin_operations import BUILTIN_OPERATIONS, SIGNIN_OPERATIONS, WEATHER_OPERATIONS
from .catalog import build_catalog, Catalog, load_declared, LOCK_FILE, MAX_DECLARATION_BYTES, OPERATIONS_FILE, read_lock
from .declarations import (
    DEFAULT_FIELD_MAX, MAX_RESPONSE_BYTES, Operation, operation_digest, OperationError, parse_operation, SCHEMA_VERSION,
)
from .outbound_call import perform, project_fields, public_address, RelayFailure
from .responder import (
    _atomic_json, MAX_PENDING, MAX_REQUEST_BYTES, PER_TICK, PROCESSED_RETENTION, PUBLISH_INTERVAL, RelayResponder,
)
from .sealed_secrets import KDF_INFO, KeyStore

__all__ = [
    "_atomic_json", "build_catalog", "BUILTIN_OPERATIONS", "Catalog", "DEFAULT_FIELD_MAX", "KDF_INFO", "KeyStore",
    "load_declared", "LOCK_FILE", "MAX_DECLARATION_BYTES", "MAX_PENDING", "MAX_REQUEST_BYTES", "MAX_RESPONSE_BYTES",
    "Operation", "operation_digest", "OperationError", "OPERATIONS_FILE", "parse_operation", "PER_TICK", "perform",
    "PROCESSED_RETENTION", "project_fields", "public_address", "PUBLISH_INTERVAL", "read_lock", "RelayFailure",
    "RelayResponder", "SCHEMA_VERSION", "SIGNIN_OPERATIONS", "WEATHER_OPERATIONS",
]
