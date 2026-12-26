"""The stack's own Postgres: which service and volume hold it, and the migrations applied to it."""

import json
import time
from typing import Dict, Mapping, Optional, Tuple

#: Mount targets of a Postgres data directory (the official image's PGDATA, and its parent from 18).
POSTGRES_DATA_TARGETS = ("/var/lib/postgresql/data", "/var/lib/postgresql")

# Runs in the stack's Postgres service: one ``app name`` line per applied migration.
APPLIED_SQL = "SELECT app || ' ' || name FROM django_migrations"
PSQL_COMMAND = (
    'psql -X -A -t -q -v ON_ERROR_STOP=1 -U "${POSTGRES_USER:-postgres}" '
    '-d "${POSTGRES_DB:-${POSTGRES_USER:-postgres}}" -c "$0"'
)
#: Errors that mean Postgres is still starting: the read is retried.
_PG_STARTING = ("the database system is starting up", "could not connect", "connection refused",
                "no such file or directory", "is not running")


def database_service(config: Mapping) -> str:
    """The service that keeps the stack's Postgres data (mounts it at a PGDATA target), or ""."""
    from ..dlux_runtime_access import _mounts

    for name, spec in (config.get("services") or {}).items():
        if not isinstance(spec, dict):
            continue
        for _kind, _source, target in _mounts(spec):
            if target.rstrip("/") in POSTGRES_DATA_TARGETS:
                return str(name)
    return ""


def database_volume(config: Mapping) -> str:
    """Docker's name for the named volume holding the stack's Postgres data, or ""."""
    from ..dlux_runtime_access import find_runtime_volume, qualified_volume_name

    for target in POSTGRES_DATA_TARGETS:
        short_name = find_runtime_volume(dict(config), target)
        if short_name:
            return qualified_volume_name(dict(config), short_name)
    return ""


def parse_applied(output: str) -> set:
    """``{(app, name)}`` from the ``app name`` lines ``APPLIED_SQL`` prints."""
    found = set()
    for line in (output or "").splitlines():
        app, _, name = line.strip().partition(" ")
        if app and name:
            found.add((app, name.strip()))
    return found


class StackDatabaseMixin:
    """Reads the applied migrations from the stack's Postgres."""

    def database_identity(self) -> Optional[Dict[str, str]]:
        """``{"volume", "created_at"}`` of the stack's Postgres data volume.

        {} when that volume does not exist (yet), None when it cannot be said.
        """
        volume = database_volume(self.compose_config_json() or {})
        if not volume:
            return None
        ok, out, err = self.run_command(
            ["docker", "volume", "inspect", volume, "--format", "{{json .CreatedAt}}"], timeout=20
        )
        if not ok:
            return {} if "no such volume" in f"{out}\n{err}".lower() else None
        try:
            created = json.loads((out or "").strip() or "null")
        except ValueError:
            return None
        return {"volume": volume, "created_at": str(created)} if created else None

    def service_running(self, service: str) -> Optional[bool]:
        """None when Docker does not say."""
        ok, entries, _ = self.get_compose_ps_entries()
        return None if not ok else any(
            entry.get("Service") == service and str(entry.get("State") or "").lower() == "running"
            for entry in entries
        )

    def applied_migrations(self, database: Optional[Mapping[str, str]]) -> Tuple[Optional[set], str]:
        """``(applied, why)``: the database's applied migrations, or None and why they cannot be read.

        Read in the stack's own Postgres service. One that is not running is
        started first, as the `up` that follows would; ``guard_started_db``
        remembers it so a refusal stops it again. No data volume means nothing
        was migrated. A stack with no Postgres service is not read ("" reason).
        """
        service = database_service(self.compose_config_json() or {})
        if not service:
            return None, ""
        running = self.service_running(service)
        if not running:
            if database == {}:
                return set(), ""
            ok, out, err = self.run_docker_compose(
                ["up", "-d", "--no-deps", "--wait", "--wait-timeout", "120", service], timeout=180
            )
            if not ok:
                detail = (err or out or "").strip().splitlines()
                return None, f"its {service} service did not start ({detail[-1][:200] if detail else 'no output'})"
            if running is False:
                # Else it may have been running all along, and nobody may stop it.
                self.guard_started_db = service
        last = ""
        for attempt in range(30):
            ok, out, err = self.run_docker_compose(
                ["exec", "-T", service, "sh", "-c", PSQL_COMMAND, APPLIED_SQL], timeout=60
            )
            if ok:
                return parse_applied(out), ""
            text = f"{out}\n{err}"
            lowered = text.lower()
            if "django_migrations" in lowered and "does not exist" in lowered:
                return set(), ""
            lines = text.strip().splitlines()
            last = lines[-1][:200] if lines else "no output"
            if not any(marker in lowered for marker in _PG_STARTING):
                break
            time.sleep(1)
        return None, f"{service} answered: {last}"

    def stop_started_database(self) -> None:
        service = getattr(self, "guard_started_db", "") or ""
        if service:
            self.run_docker_compose(["stop", service], timeout=120)
            self.guard_started_db = ""
