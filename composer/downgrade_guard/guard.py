"""The guard itself: compares the target with the records, the containers and the database, refuses or warns, and records what was deployed."""

from typing import Dict, List, Optional, Tuple

from .. import dlux_key_env
from .deploy_record import (
    read_record, read_record_database, RECORD, record_payload, record_warning, stale_database, stale_note, write_record,
)
from .release_versions import below_runtime_floor, downgrades, effective_target, newest
from .rollback_rule import rollback_verdict, rollback_warning
from .shipped_migrations import merged_known, unknown_migrations


def migration_refusal(image: str, unknown: List[Tuple[str, str]], why: str = "") -> str:
    """The refusal for a database holding migrations ``image`` does not know."""
    shown = ", ".join(f"{app}.{name}" for app, name in unknown[:6])
    more = f" and {len(unknown) - 6} more" if len(unknown) > 6 else ""
    lines = [
        f"Refusing to deploy {image}: this database has {len(unknown)} migration(s) the image does not "
        f"know ({shown}{more}), so newer code migrated it" + (f", and {why}" if why else "") + "."
    ]
    lines.append(
        "Migrations do not run backwards, and older code on a newer schema can fail or write data the "
        "newer release then reads wrongly. That holds whatever the deploy records say: a restored or "
        "moved database carries its schema with it."
    )
    lines.append(
        "Deploy a release at least as new as the one that migrated it. To go back on purpose, restore a "
        "database backup taken before the newer release first, then deploy with --force."
    )
    return "\n".join(lines)


def refusal(
    image: str, found: List[Tuple[str, str, str]], unlabeled: bool, extra: Optional[List[str]] = None,
    database_fits: bool = False,
) -> str:
    """The refusal by version. ``database_fits``: the database was read and holds nothing ``image`` does not know."""
    if unlabeled:
        reasons = [
            "it carries no app or DjangoLux version label, so nothing shows it is not "
            "older than the release this deployment already ran"
        ]
    else:
        reasons = [f"{label} {wanted} is older than {recorded}" for label, wanted, recorded in found]
    reasons += list(extra or [])
    lines = [f"Refusing to deploy {image}: " + "; ".join(reasons) + "."]
    if database_fits:
        lines.append(
            "Composer read the database: it holds no migration this image does not know, so the newer release left "
            "no newer schema behind (its migrations did not run, or it had none)."
        )
        lines.append(
            "To go back to this image, run './start.sh --force'. No database backup has to be restored for it, and "
            "restoring one would lose what was written since."
        )
        return "\n".join(lines)
    lines.append(
        "The database was migrated by the newer release. Migrations do not run "
        "backwards, and older code on a newer schema can fail or write data the "
        "newer release then reads wrongly."
    )
    lines.append(
        "Deploy a release at least as new. To go back on purpose, restore a database "
        "backup taken before the newer release first, then deploy with --force."
    )
    return "\n".join(lines)


class GuardMixin:
    """Pre-``up`` refusal of an app image older than the deployed release."""

    def downgrade_guard(self) -> Tuple[bool, str]:
        """``(ok, message)``. Remembers the target for ``record_deployed_release``."""
        self.guard_target = None
        self.guard_started_db = ""
        if getattr(self, "dev_mode", False) or getattr(self, "build_images", False):
            return True, ""
        image, services = self.app_image_target()
        if not image:
            return True, ""
        target = self.target_app_versions(image, services)
        if target is None:
            return True, ""
        self.guard_volume = self.runtime_volume()
        runtime = self.runtime_state(self.guard_volume)
        database = self.database_identity()
        applied, applied_reason = self.applied_migrations(database)
        known: Dict[str, set] = {}
        project: set = set()
        if applied:
            groups = self.target_migrations(image, runtime)
            if groups is None:
                applied, applied_reason = None, f"the migrations {image} ships could not be listed"
            else:
                known, project = merged_known(groups)
        if applied is None and applied_reason:
            self.warn_operator(
                f"The downgrade guard could not compare this database's migrations with {image}: "
                f"{applied_reason}. It compared the deploy records and the app containers only."
            )
        records = []
        for where, recorded, recorded_database in (
            (str(RECORD), read_record(), read_record_database()),
            ("its copy on the DjangoLux runtime volume", runtime.get("record") or {},
             runtime.get("record_database") or {}),
        ):
            why = stale_database(recorded_database, database) if recorded else ""
            if why:
                self.note_operator(stale_note(where, why, applied is not None))
                continue
            records.append(recorded)
        self.guard_records = newest(*records)
        self.guard_target = (image, target)
        baked = target.get("dlux", "")
        if dlux_key_env.unopenable(runtime.get("secrets_key") or {}, baked):
            # Whatever release the volume runs: smtp-relay runs the image's DjangoLux.
            if getattr(self, "force", False):
                return True, f"--force: Deploying {image}: {dlux_key_env.refusal(baked)}"
            self.stop_started_database()
            return False, f"Refusing to deploy {image}: {dlux_key_env.refusal(baked)}"
        floor = newest(self.guard_records, self.deployed_app_versions(services))
        runtime_reason = below_runtime_floor(target, runtime) if target.get("dlux") else None
        running = effective_target(target, runtime)
        found = downgrades(running, floor)
        unlabeled = not target and bool(floor)
        unknown = unknown_migrations(applied or set(), known)
        if not found and not unlabeled and not runtime_reason and not unknown:
            return True, ""
        own = sorted({app for app, _ in unknown} & project)
        why = ""
        if own:
            why = f"the project's own app{'s' if len(own) > 1 else ''} {', '.join(own)} {'are' if len(own) > 1 else 'is'} among them"
        elif not unlabeled and not runtime_reason and all(label == "DjangoLux" for label, _, _ in found):
            allowed, verdict = rollback_verdict(
                running.get("dlux", ""), floor.get("dlux", ""), unknown,
                self.readable_releases(image, services, runtime, unknown),
            )
            if allowed:
                self.warn_operator(rollback_warning(running["dlux"], verdict))
                return True, ""
            why = verdict
        if found or unlabeled or runtime_reason:
            extra = [runtime_reason] if runtime_reason else []
            if unknown:
                extra.append(f"the database has {len(unknown)} migration(s) it does not know")
            if why and (unknown or found):
                extra.append(why)
            # An app the image does not ship may be the newer release's, so it counts here.
            fits = applied is not None and all(name in known.get(app, ()) for app, name in applied)
            message = refusal(image, found, unlabeled, extra, database_fits=fits)
        else:
            message = migration_refusal(image, unknown, why)
        if getattr(self, "force", False):
            return True, "--force: " + message.splitlines()[0].replace("Refusing to deploy", "Deploying", 1)
        self.stop_started_database()
        return False, message

    def record_deployed_release(self) -> None:
        """After ``up`` ran the migrator: raise the record to the deployed release."""
        target = getattr(self, "guard_target", None)
        if not target:
            return
        image, values = target
        force = bool(getattr(self, "force", False))
        identity = self.deployed_image_identity(image)
        if not force:
            values = newest(getattr(self, "guard_records", None) or {}, values)
        if not values and not force and not identity:
            return
        database = self.database_identity()
        reason = write_record(values, image, replace=True, identity=identity, database=database)
        volume = getattr(self, "guard_volume", "") or ""
        runtime_reason = (
            self.write_runtime_record(volume, record_payload(values, image, identity, database)) if volume else None
        )
        if reason and (runtime_reason or not volume):
            self.warn_operator(record_warning(reason, runtime_reason or ""))
        elif reason:
            self.append_console(
                f"Downgrade record kept on the runtime volume only: {RECORD} ({reason})."
            )

    def note_operator(self, message: str) -> None:
        """A note for the terminal and the console log; not a deploy warning."""
        print(f"\nℹ {message}", flush=True)
        self.append_console(message)

    def warn_operator(self, message: str) -> None:
        """A warning the operator must see: terminal, console log and deploy status."""
        warnings = getattr(self, "deploy_warnings", None)
        if warnings is None:
            warnings = self.deploy_warnings = []
        if message in warnings:
            return
        warnings.append(message)
        print(f"\n⚠ {message}", flush=True)
        self.append_console(f"WARNING: {message}")
