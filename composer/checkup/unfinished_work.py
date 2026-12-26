"""What a `check --fix` left on its old state: the record, the report of a run that stopped, and the `pending-recreate` finding."""

from pathlib import Path
from typing import Any, Dict, List, Optional

from .. import stack_lifecycle
from .findings import _result, FAIL, WARN


def only_restarts(entry: Dict[str, Any]) -> bool:
    """Whether a restart is all this recorded proxy needs."""
    return bool(entry.get("started")) and not entry.get("outdated")


class UnfinishedWorkMixin:
    def _record_left(self, rows: List[Dict[str, Any]], services, restart: bool = False, outdated: bool = False) -> None:
        """Remember what a run left on its old state, for ``pending-recreate``."""
        left: Dict[str, str] = {}
        started: Dict[str, str] = {}
        for row in rows:
            if row.get("state") in stack_lifecycle.LIVE_STATES and row.get("id") and row["service"] in set(services):
                left.setdefault(row["service"], row["id"])
                started.setdefault(row["service"], str(row.get("started_at") or ""))
        if left:
            try:
                stack_lifecycle.record_pending(Path("."), left, started=started if restart or outdated else None, outdated=outdated)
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
            ), *self._name_exposed(baseline.get("containers") or [])]
        rows = baseline.get("containers") or []
        live = {row["service"] for row in rows if row.get("state") in stack_lifecycle.LIVE_STATES}
        diff = stack_lifecycle.changes(baseline["definitions"], stack_lifecycle.definitions(after))
        forced = set(getattr(self, "_fix_force_recreate", None) or ()) & (live - set(stack_lifecycle.RESIDENT_SERVICES))
        stale = self._stale_proxies(baseline, after) & live
        with self._deployment_environment():
            outdated = {name for name in stale if self._takes_its_file(name)[0] is False}
        changed = stack_lifecycle.ordered((set(diff["changed"]) & live) | forced | outdated)
        reload = sorted(stale - set(changed))
        entries = []
        if changed:
            self._record_left(rows, [name for name in changed if name not in outdated])
            self._record_left(rows, outdated, outdated=True)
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
        return entries + self._name_exposed(rows)

    def _name_exposed(self, rows: List[Dict[str, Any]], recreated=()) -> List[Dict[str, Any]]:
        """The failure for proxies that still run without the stored-files repair. ``check`` goes on saying so."""
        left = set(getattr(self, "_fix_exposed", None) or ()) - set(recreated) - set(getattr(self, "_fix_restarted", None) or ())
        if not left:
            return []
        known = stack_lifecycle.read_pending(Path("."))
        outdated = set(getattr(self, "_fix_outdated", None) or ())
        self._record_left(rows, [name for name in left - set(known) if name in outdated], outdated=True)
        self._record_left(rows, [name for name in left - set(known) if name not in outdated], restart=True)
        try:
            stack_lifecycle.mark_exposed(Path("."), left)
        except OSError:
            pass
        return [_result(FAIL, "fix:stored-files", self._still_open(sorted(left)), fix=self._way_to_close(sorted(left)))]

    @staticmethod
    def _still_open(proxies: List[str]) -> str:
        return (f"{stack_lifecycle.join(proxies)} still serve{'s' if len(proxies) == 1 else ''} the stored files as before the "
                "repair: the file is right, and the running proxy has not read it.")

    @staticmethod
    def _way_to_close(proxies: List[str]) -> str:
        """Its container takes the file only after a recreate, or only needs a restart: the record says which."""
        recorded = stack_lifecycle.read_pending(Path("."))
        restart = [name for name in proxies if only_restarts(recorded.get(name) or {})]
        recreate = [name for name in proxies if name not in restart]
        steps = [f"'{stack_lifecycle.APPLY_COMMAND}'"] if recreate else []
        steps += [f"'./start.sh restart {' '.join(restart)}'"] if restart else []
        return f"Run {' and '.join(steps)}."

    def _check_stored_files(self) -> Dict[str, Any]:
        """``stored-files`` for the files, and for a proxy that runs without their repair."""
        found = self._check_media_privacy()
        recorded = stack_lifecycle.read_pending(Path("."))
        if found["level"] == FAIL or not any(entry.get("exposed") for entry in recorded.values()):
            return found
        left = [name for name in self._still_pending(recorded) if recorded[name].get("exposed")]
        if not left:
            return found
        return _result(FAIL, "stored-files", "SECURITY: " + self._still_open(left), fix=self._way_to_close(left))

    def _still_pending(self, recorded: Dict[str, Dict[str, Any]]) -> List[str]:
        current: Dict[str, set] = {}
        started: Dict[str, str] = {}
        for row in self._container_states():
            if row.get("id"):
                current.setdefault(row["service"], set()).add(row["id"])
                started[row["id"]] = str(row.get("started_at") or "")
        return stack_lifecycle.still_pending(recorded, current, started)

    def _check_pending_recreate(self) -> Optional[Dict[str, Any]]:
        """Services ``check --fix`` left on their old definition, until their container is replaced."""
        recorded = stack_lifecycle.read_pending(Path("."))
        if not recorded:
            return None
        pending = self._still_pending(recorded)
        if not pending:
            return None
        restart = [name for name in pending if only_restarts(recorded[name])]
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
