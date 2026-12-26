"""What a `check --fix` left on its old state: the record, the report of a run that stopped, and the `pending-recreate` finding."""

from pathlib import Path
from typing import Any, Dict, List, Optional

from .. import stack_lifecycle
from .findings import _result, WARN


class UnfinishedWorkMixin:
    def _record_left(self, rows: List[Dict[str, Any]], services, restart: bool = False) -> None:
        """Remember what a run left on its old state, for ``pending-recreate``."""
        left: Dict[str, str] = {}
        started: Dict[str, str] = {}
        for row in rows:
            if row.get("state") in stack_lifecycle.LIVE_STATES and row.get("id") and row["service"] in set(services):
                left.setdefault(row["service"], row["id"])
                started.setdefault(row["service"], str(row.get("started_at") or ""))
        if left:
            try:
                stack_lifecycle.record_pending(Path("."), left, started=started if restart else None)
            except OSError:
                pass

    def _report_unfinished(self, baseline: Optional[Dict[str, Any]]) -> List[Dict[str, Any]]:
        """After a run the filesystem stopped: which running services its finished repairs changed. Touches none."""
        if baseline is None:
            return []
        join = stack_lifecycle.join
        with self._deployment_environment():
            after = self.compose_config_json()
        if not after:
            return [_result(
                WARN, "fix:recreate",
                "The fix stopped, and Composer cannot read the Compose configuration to say which services it changed. "
                f"Run '{stack_lifecycle.APPLY_COMMAND}' once 'check --fix' has finished.",
            )]
        rows = baseline.get("containers") or []
        live = {row["service"] for row in rows if row.get("state") in stack_lifecycle.LIVE_STATES}
        diff = stack_lifecycle.changes(baseline["definitions"], stack_lifecycle.definitions(after))
        forced = set(getattr(self, "_fix_force_recreate", None) or ()) & (live - set(stack_lifecycle.RESIDENT_SERVICES))
        stale = self._stale_proxies(baseline, after) & live
        with self._deployment_environment():
            outdated = {name for name in stale if not self._runs_its_definition(name)}
        changed = stack_lifecycle.ordered((set(diff["changed"]) & live) | forced | outdated)
        reload = sorted(stale - set(changed))
        entries = []
        if changed:
            self._record_left(rows, changed)
            entries.append(_result(
                WARN, "fix:recreate",
                f"The fix stopped after it had changed {join(changed)}, which keep{'s' if len(changed) == 1 else ''} "
                f"running the definition from before. Run '{stack_lifecycle.APPLY_COMMAND}' once 'check --fix' has "
                "finished.",
            ))
        if reload:
            self._record_left(rows, reload, restart=True)
            entries.append(_result(
                WARN, "fix:recreate",
                f"The fix stopped after it had changed the file {join(reload)} "
                f"{'reads' if len(reload) == 1 else 'read'}. Run './start.sh restart {' '.join(reload)}' once "
                "'check --fix' has finished.",
            ))
        return entries

    def _check_pending_recreate(self) -> Optional[Dict[str, Any]]:
        """Services ``check --fix`` left on their old definition, until their container is replaced."""
        recorded = stack_lifecycle.read_pending(Path("."))
        if not recorded:
            return None
        current: Dict[str, set] = {}
        started: Dict[str, str] = {}
        for row in self._container_states():
            if row.get("id"):
                current.setdefault(row["service"], set()).add(row["id"])
                started[row["id"]] = str(row.get("started_at") or "")
        pending = stack_lifecycle.still_pending(recorded, current, started)
        if not pending:
            return None
        restart = [name for name in pending if recorded[name].get("started")]
        if len(restart) == len(pending):
            return _result(
                WARN, "pending-recreate",
                f"{stack_lifecycle.join(pending)} still run{'s' if len(pending) == 1 else ''} the configuration from "
                f"before 'check --fix' changed its file ({min(recorded[name]['since'] for name in pending)}).",
                fix=f"Run './start.sh restart {' '.join(pending)}'.",
            )
        join = stack_lifecycle.join
        since = min(recorded[name]["since"] for name in pending)
        one = len(pending) == 1
        message = (
            f"{join(pending)} still run{'s' if one else ''} the Compose definition from before 'check --fix' "
            f"changed it ({since})"
        )
        if set(pending) & set(stack_lifecycle.RESIDENT_SERVICES):
            message += (
                "; an Operations panel apply runs inside composer-agent and composer-executor, so it cannot "
                "recreate them"
            )
        return _result(
            WARN, "pending-recreate", message + ".",
            fix=f"Run '{stack_lifecycle.APPLY_COMMAND}' on the server: it recreates "
            f"{'it' if one else 'them'} on the changed files."
            + (f" Then run './start.sh restart {' '.join(restart)}'." if restart else ""),
        )
