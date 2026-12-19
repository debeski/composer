"""``DLUX_KEY``: pass it to the services that open stored secrets, and say which key they need.

DjangoLux 1.19 locks the secrets it stores, and the backups made with the server
key, with ``DLUX_KEY``. The services that open them are the ones that already get
``DJANGO_SECRET_KEY``: ``web``, ``worker`` and ``smtp-relay``. The repair adds one
line after that one, in the same block and form, as DjangoLux's scaffold has it::

      DJANGO_SECRET_KEY: ${DJANGO_SECRET_KEY:-local_secret}
      DLUX_KEY: ${DLUX_KEY:-}

``preview`` and ``migrate`` touch nothing else, archive the original under
``.xclude/composer-check/<UTC>/dlux-key/`` and recreate nothing. Nothing here
reads the secrets file or writes a key.

DjangoLux's worker publishes ``state/secrets-key.json`` on the runtime volume:
whether the stored secrets are locked with ``DLUX_KEY``, the key's one-way
fingerprint, and the first release that opens them.
"""

from __future__ import annotations

import hashlib
import hmac
import re
from pathlib import Path
from typing import Any, Dict, List, Mapping, Sequence, Tuple

from . import versions
from .stack_cleanup import StackCleanupError, _archive_root, _project_file
from .stack_schema import ensure_writable, preview_diff, write_updates
from .worker_migration import _services, _span

KEY = "DLUX_KEY"
VALUE = "${DLUX_KEY:-}"
BESIDE = "DJANGO_SECRET_KEY"
#: The first DjangoLux that reads it.
FLOOR = (1, 19, 0)
FIRST_RELEASE = "1.19.0b1"
MIN_LENGTH = 32
STATE_FILE = "secrets-key.json"
REVERT = "./start.sh run -m web dlux_key revert"

_BESIDE_LINE = re.compile(rf"""(?m)^([ \t]+)(-[ \t]*)?["']?{BESIDE}["']?[ \t]*[:=][^\n]*$""")
_KEY_LINE = re.compile(rf"""(?m)^[ \t]+(?:-[ \t]*)?["']?{KEY}["']?[ \t]*[:=]""")


def fingerprint(key: str) -> str:
    """DjangoLux's ``dlux.sealing.fingerprint``: tells two keys apart, gives neither away."""
    return hmac.new(str(key).encode(), b"dlux:key-fingerprint", hashlib.sha256).hexdigest()[:32] if key else ""


def read_state(payload) -> Dict[str, Any]:
    """``{"locked", "fingerprint", "first_release"}`` from ``secrets-key.json``'s content; {} when unusable."""
    if not isinstance(payload, dict) or not isinstance(payload.get("locked_with_dlux_key"), bool):
        return {}
    return {
        "locked": payload["locked_with_dlux_key"],
        "fingerprint": str(payload.get("fingerprint") or ""),
        "first_release": str(payload.get("first_release") or FIRST_RELEASE),
    }


def unopenable(state: Mapping[str, Any], release: str) -> bool:
    """Are the stored secrets locked with a key ``release`` cannot use? An unreadable version is no."""
    if not state.get("locked") or versions.try_parse(release) is None:
        return False
    return not versions.at_least(release, str(state.get("first_release") or FIRST_RELEASE))


def refusal(release: str) -> str:
    return (
        f"The stored secrets are locked with {KEY}, which DjangoLux {release} cannot open: two-factor sign-in and "
        f"mail would stop. Run '{REVERT}' first, wait a few seconds, then go back."
    )


def _environment(service: Any) -> Dict[str, Any]:
    environment = service.get("environment") if isinstance(service, dict) else None
    if isinstance(environment, list):
        return {str(item).partition("=")[0]: str(item).partition("=")[2] for item in environment}
    return environment if isinstance(environment, dict) else {}


def missing_services(model: Mapping[str, Any]) -> List[str]:
    """The services the resolved Compose model gives ``DJANGO_SECRET_KEY`` but no ``DLUX_KEY``."""
    services = model.get("services") if isinstance(model.get("services"), dict) else {}
    return sorted(
        name for name, body in services.items()
        if BESIDE in _environment(body) and KEY not in _environment(body)
    )


def _apply(contents: str) -> Tuple[str, List[str]]:
    """``(contents, services)`` with the line added to each service block that lacks it. Idempotent."""
    spans = sorted((span, name) for name in _services(contents) if (span := _span(contents, name)) is not None)
    added: List[str] = []
    for (start, end), name in reversed(spans):
        block = contents[start:end]
        beside = _BESIDE_LINE.search(block)
        if beside is None or _KEY_LINE.search(block):
            continue
        indent, dash = beside.group(1), beside.group(2)
        line = f'{indent}{dash}{KEY}={VALUE}' if dash else f"{indent}{KEY}: {VALUE}"
        contents = contents[:start] + block[:beside.end()] + "\n" + line + block[beside.end():] + contents[end:]
        added.insert(0, name)
    return contents, added


def transform(contents: str) -> str:
    return _apply(contents)[0]


def _plan(project_root: Path, compose_files: Sequence[str], strict: bool) -> Tuple[Dict[Path, str], List[str]]:
    updates: Dict[Path, str] = {}
    services: List[str] = []
    for value in compose_files:
        try:
            path = _project_file(project_root, value)
        except StackCleanupError:
            if strict:
                raise
            continue
        original = path.read_text(encoding="utf-8")
        candidate, added = _apply(original)
        if candidate != original:
            updates[path] = candidate
            services += [name for name in added if name not in services]
    return updates, services


def preview(project_root, compose_files: Sequence[str]) -> Dict[str, Any]:
    root = Path(project_root).resolve()
    updates, services = _plan(root, compose_files, strict=False)
    return {
        "files": sorted(str(path.relative_to(root)) for path in updates),
        "services": services,
        "diff": preview_diff(root, updates) if updates else "",
    }


def migrate(project_root, compose_files: Sequence[str]) -> Dict[str, Any]:
    root = Path(project_root).resolve()
    updates, services = _plan(root, compose_files, strict=True)
    result: Dict[str, Any] = {
        "applied": False,
        "files": sorted(str(path.relative_to(root)) for path in updates),
        "services": services,
        "backup_root": "",
    }
    if not updates:
        return result
    ensure_writable(root, updates)
    archive = _archive_root(root)
    write_updates(root, updates, archive / "dlux-key")
    result["backup_root"] = str(archive)
    result["applied"] = True
    return result
