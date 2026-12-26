"""The operations in force: the built-in ones, and the declared ones whose exact digest the lock file approves."""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from .builtin_operations import BUILTIN_OPERATIONS
from .declarations import Operation, OperationError, parse_operation, SCHEMA_VERSION

MAX_DECLARATION_BYTES = 256 * 1024

OPERATIONS_FILE = "operations.json"
LOCK_FILE = "operations.lock"


def _read_bounded_json(path: Path, limit: int) -> Any:
    try:
        if path.stat().st_size > limit:
            raise OperationError(f"{path.name} is larger than {limit // 1024} KiB")
        return json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return None
    except (OSError, ValueError, RecursionError) as exc:
        raise OperationError(f"{path.name} is not readable JSON ({exc.__class__.__name__})") from None


@dataclass
class Catalog:
    """The operations in force, and why any declared one is not."""

    operations: Dict[str, Operation] = field(default_factory=dict)
    problems: List[Dict[str, str]] = field(default_factory=list)
    unapproved: List[str] = field(default_factory=list)
    signature: str = ""


def read_lock(relay_dir: Path) -> Dict[str, str]:
    try:
        data = _read_bounded_json(relay_dir / LOCK_FILE, MAX_DECLARATION_BYTES)
    except OperationError:
        return {}
    ops = data.get("operations") if isinstance(data, dict) else None
    return {str(k): str(v) for k, v in ops.items()} if isinstance(ops, dict) else {}


def load_declared(relay_dir: Path) -> Tuple[Dict[str, Operation], List[Dict[str, str]]]:
    """Parse ``relay/operations.json``: valid operations, and the problems found."""
    operations: Dict[str, Operation] = {}
    problems: List[Dict[str, str]] = []
    try:
        data = _read_bounded_json(relay_dir / OPERATIONS_FILE, MAX_DECLARATION_BYTES)
    except OperationError as exc:
        return {}, [{"name": "", "reason": str(exc)}]
    if data is None:
        return {}, []
    listed = data.get("operations") if isinstance(data, dict) and data.get("schema_version") == SCHEMA_VERSION else None
    if not isinstance(listed, list):
        return {}, [{"name": "", "reason": "operations.json needs schema_version 1 and an 'operations' list"}]
    for raw in listed[:64]:
        try:
            operation = parse_operation(raw)
        except OperationError as exc:
            problems.append({"name": str(raw.get("name", "")) if isinstance(raw, dict) else "", "reason": str(exc)})
            continue
        if operation.name in operations:
            problems.append({"name": operation.name, "reason": "declared twice"})
            continue
        operations[operation.name] = operation
    return operations, problems


def build_catalog(relay_dir: Optional[Path]) -> Catalog:
    catalog = Catalog()
    for raw in BUILTIN_OPERATIONS:
        operation = parse_operation(raw, builtin=True)
        catalog.operations[operation.name] = operation
    if relay_dir is None:
        return catalog
    declared, catalog.problems = load_declared(relay_dir)
    lock = read_lock(relay_dir)
    for name, operation in declared.items():
        if name in catalog.operations:
            catalog.problems.append({"name": name, "reason": "clashes with a built-in operation"})
        elif lock.get(name) != operation.digest:
            catalog.unapproved.append(name)
        else:
            catalog.operations[name] = operation
    catalog.signature = hashlib.sha256(json.dumps(
        [{name: operation.describe() for name, operation in catalog.operations.items()}, sorted(catalog.unapproved), catalog.problems],
        sort_keys=True,
    ).encode()).hexdigest()
    return catalog
