"""The walk's summary in words: totals, example entries, what a grant could not change and what to run on the host instead."""

from __future__ import annotations

import os
from typing import Dict, List

from .access_rule import APP_GID


def totals(summary: dict) -> Dict[str, int]:
    keys = ("entries", "wrong", "changed", "hardlinks", "errors", "reverted", "skipped", "kept")
    return {key: sum(int(item.get(key) or 0) for item in summary.get("targets", [])) for key in keys}


def examples(summary: dict, limit: int = 3) -> str:
    shown = []
    for item in summary.get("targets", []):
        for entry in item.get("sample", []):
            path = item["label"] if entry["path"] == "." else f"{item['label'].rstrip('/')}/{entry['path']}"
            shown.append(f"{path} ({entry['kind']} {entry['owner']} {entry['mode']}, needs {entry['needs']})")
            if len(shown) >= limit:
                return "; ".join(shown)
    return "; ".join(shown)


def _quote(path: str) -> str:
    import shlex

    return shlex.quote(path)


def failures(summary: dict, limit: int = 3) -> str:
    """The entries a grant could not change: path, owner and mode, what it needs, and why."""
    shown = []
    for item in summary.get("targets", []):
        for entry in item.get("failed", []):
            path = item["label"] if entry["path"] == "." else f"{item['label'].rstrip('/')}/{entry['path']}"
            shown.append(
                f"{path} ({entry['kind']} {entry['owner']} {entry['mode']}, needs {entry['needs']}: {entry['error']})"
            )
            if len(shown) >= limit:
                return "; ".join(shown)
    return "; ".join(shown)


def host_commands(summary: dict, gid: int = APP_GID, limit: int = 3) -> List[str]:
    """What to run on the host for the entries a grant could not change.

    A bind mount's folder is the host's own: on Docker Desktop, or a filesystem
    that refuses a container's chmod, only the host can change it. A named
    volume lives on Docker's disk, where the walk runs as root; a refusal there
    is the volume driver's.
    """
    commands: List[str] = []
    for item in summary.get("targets", []):
        host = item.get("host")
        for entry in item.get("failed", []):
            if host:
                path = host if entry["path"] == "." else os.path.join(host, entry["path"])
                group = entry["owner"].partition(":")[2]
                if group not in {"0", str(gid), "-"}:
                    commands.append(f"sudo chgrp {gid} {_quote(path)}")
                bits = entry["needs"].replace("x", "X") if entry["kind"] == "dir" else entry["needs"]
                commands.append(f"sudo chmod g+{bits} {_quote(path)}")
            else:
                commands.append(
                    f"check the volume driver of {item['label']}: it refused root's chmod ({entry['error']})"
                )
            if len(commands) >= limit:
                return list(dict.fromkeys(commands))
    return list(dict.fromkeys(commands))


def refusal(summary: dict, uid: int, gid: int, then: str, outcome: str = "") -> str:
    """Why a grant failed, entry by entry, and what to run on the host instead."""
    counts = totals(summary)
    errors = counts["errors"] or 1
    text = (
        f"Could not give uid {uid} (gid {gid}) access to {errors} entr{'y' if errors == 1 else 'ies'} "
        f"of the app's data{outcome}"
    )
    detail = failures(summary)
    if detail:
        text += f": {detail}"
    commands = host_commands(summary, gid)
    if commands:
        text += ". On the host, run: " + "; ".join(commands) + f"; then {then}"
    return text + "."
