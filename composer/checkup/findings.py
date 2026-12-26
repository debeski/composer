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


def repair_trouble(results: List[Dict[str, Any]], fixed: List[Dict[str, Any]]) -> List[str]:
    """Why a `check --fix` did not do its work, for the Operations card; empty when its repairs worked.

    A repair failed, the run was refused or cut short, or nothing was repaired: every repair was held back (by a
    file with mixed line endings, a repository that owns the files), or Compose could not say what there is to repair.
    """
    failed = [entry for entry in fixed if entry.get("level") == FAIL] + [
        entry for entry in results if entry.get("level") == FAIL and entry.get("name") in ("check", "check-fix")
    ]
    if failed:
        return [str(entry.get("message") or "") for entry in failed]
    # A warning of the owner repair names the files it left alone beside those it gave back.
    repaired = any(
        str(entry.get("name") or "").startswith("fix:") and entry.get("name") not in ("fix:recreate", "fix:leftover-files")
        and (entry.get("level") != WARN or entry.get("name") == "fix:stack-file-owner") for entry in fixed
    )
    left = [entry for entry in fixed if entry.get("level") == WARN] or [e for e in results if e.get("level") == FAIL]
    if repaired or not left:
        return []
    return [f"Nothing was repaired. {left[0].get('message') or ''}"]


def panel_exit(results: List[Dict[str, Any]], fixed: List[Dict[str, Any]]) -> int:
    """The exit code of an Operations panel apply, which tells a repair that did not work from a problem it leaves."""
    if repair_trouble(results, fixed):
        return 1
    return FINDINGS_REMAIN if any(entry.get("level") == FAIL for entry in results) else 0
