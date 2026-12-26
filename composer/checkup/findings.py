"""One finding of `check`: its level, its shape, and the finding for a fix the filesystem stopped."""

from typing import Any, Dict, List

from .. import safe_files
from ..executor_protocol import FINDINGS_REMAIN

OK = "ok"
WARN = "warn"
FAIL = "fail"

_ICONS = {OK: "✔", WARN: "⚠", FAIL: "✖"}


def _result(level: str, name: str, message: str, fix: str = "", manual: str = "") -> Dict[str, Any]:
    """One finding. ``manual`` is the step by hand the end-of-run summary names
    when ``check --fix`` has run and cannot repair it (``guidance.summary``)."""
    entry = {"level": level, "name": name, "message": message}
    if fix:
        entry["fix"] = fix
    if manual:
        entry["manual"] = manual
    return entry


def _stopped(exc: OSError, command: str = "check --fix") -> Dict[str, Any]:
    """The finding for a fix the filesystem stopped: a full disk, a folder Composer cannot write."""
    if isinstance(exc, safe_files.NotUtf8Error):
        return _result(FAIL, "check-fix", f"The fix stopped: {exc}", fix="Save that file as UTF-8, then run it again.")
    where = f" ({exc.filename})" if exc.filename else ""
    return _result(
        FAIL, "check-fix",
        f"The fix stopped: {exc.strerror or exc}{where}. A file it had not finished is as it was, and no service was recreated.",
        fix="Free some disk space, or make the project folder and .xclude/ writable for the user that runs ./start.sh, "
        f"then run './start.sh {command}' again.",
    )


def failed_repairs(results: List[Dict[str, Any]], fixed: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """The entries that say a `check --fix` did not do its work: a repair that failed, a run refused or cut short."""
    return [entry for entry in fixed if entry.get("level") == FAIL] + [
        entry for entry in results if entry.get("level") == FAIL and entry.get("name") in ("check", "check-fix")
    ]


def panel_exit(results: List[Dict[str, Any]], fixed: List[Dict[str, Any]]) -> int:
    """The exit code of an Operations panel apply, which tells a failed repair from a problem it leaves."""
    if failed_repairs(results, fixed):
        return 1
    return FINDINGS_REMAIN if any(entry.get("level") == FAIL for entry in results) else 0
