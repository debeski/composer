"""Refuse to deploy an app image older than the release the database was migrated by.

Migrations only run forwards. Once a newer image's migrator has changed the
schema, the older image's code may fail on it or write rows the newer schema
reads wrongly, and nothing undoes that. The break-it run (2026-11-25, finding
#11) set ``WEB_IMAGE`` back from an app release on DjangoLux 1.16.3 to an older one
(DjangoLux 1.15.1) and a plain ``./start.sh`` deployed it over the migrated
database.

The guard runs before every ``up`` and compares the target app image with the
newest image this deployment has deployed:

- the images of the app containers that have started, which are what last ran
  the migrator (even when they failed their health check afterwards); one that
  was only created ran nothing;
- the record Composer keeps after each ``up``, which survives a ``down`` that
  removed those containers. It is written twice: to ``RECORD`` in the deploy
  root, and to ``RUNTIME_RECORD`` on the DjangoLux runtime volume, so a deploy
  root Composer cannot write still keeps one. The newer of the two counts.
  Each names the stack's Postgres data volume and its creation time; a record
  whose volume is gone or was recreated (``down -v``, a restore onto a new
  volume) describes another database, so it does not refuse, and the next ``up``
  replaces it. A record without that field counts as before.

Versions come from image labels DjangoLux project images already carry: the
baked DjangoLux version (``org.<project>.dlux_baked_version``) and the app
version in the project release manifest (``org.dlux.project.release-manifest``,
falling back to ``org.opencontainers.image.version``). So the record's ``dlux``
is the newest *baked* DjangoLux deployed, not the release that runs: an inline
update activates a newer release on the runtime volume without a deploy, and the
record keeps the image's version. DjangoLux's supervisor serves a volume release
only while it is newer than the baked package, so an image baked older than the
active release still runs the active release. The target's DjangoLux is
therefore the active release when that is newer than the baked version and the
image meets its floor (``effective_target``); the floor check below refuses an
image that release cannot run on. A dimension either side does not label is not
compared; a target that labels neither while the recorded release did is
refused, since nothing shows it is not older.

The baked DjangoLux version is also checked against the image floor of the
release the runtime volume has active (``requires.baked_image`` in
``releases/<active>/dlux/release-manifest.json``, legacy ``image_baseline``). A
DjangoLux 1.17+ image below that floor serves its baked package instead; an older
image runs its own supervisor, which never checks, so this guard is the only
defence there. It is read in a throwaway Composer container with the volume
mounted read-only, and only when the volume already exists.

The records can describe another database than the one the stack has (a host
move, a disaster-recovery restore into a new volume, a fresh clone), so the
database is also asked directly: its ``django_migrations`` rows are read in the
stack's own Postgres service (``exec``, no new network path), and the migrations
the target image ships are listed in a throwaway container of that image
(``--network none``, ``--pull never``, read-only, nothing imported). A database
holding a migration of an app the target ships but does not know was migrated by
newer code, whatever the records say.

Older DjangoLux code on a newer schema follows the rule DjangoLux's own rollback
follows (``migrations.rollback_compatible`` in the DjangoLux release manifest):
it is allowed, with a warning, only when the release being left declares it, and
so does every release between it and the target that Composer can read (the
releases on the runtime volume, the images it deployed). The release being left
must be readable, and, when the database has migrations the target does not
know, it must know every one of them. A project app's own migrations, and an
older app version, are never covered by that rule.

``--force`` deploys anyway and makes the forced release the new record.
"""

from .app_images import AppImagesMixin
from .deploy_record import (
    read_deployed_image, read_record, read_record_database, RECORD, record_payload, repo_digest_for, write_record,
)
from .guard import GuardMixin
from .release_versions import effective_target, label_versions
from .rollback_rule import rollback_verdict, RollbackRuleMixin
from .runtime_volume import RUNTIME_STATE_SCRIPT, RUNTIME_WRITE_SCRIPT, RuntimeVolumeMixin
from .shipped_migrations import (
    group_manifest, merged_known, MIGRATIONS_SCRIPT, parse_scan, ShippedMigrationsMixin, unknown_migrations,
)
from .stack_database import parse_applied, StackDatabaseMixin


class DowngradeGuardMixin(
    AppImagesMixin,
    RuntimeVolumeMixin,
    StackDatabaseMixin,
    ShippedMigrationsMixin,
    RollbackRuleMixin,
    GuardMixin,
):
    """Pre-``up`` refusal of an app image older than the deployed release."""


__all__ = [
    "DowngradeGuardMixin", "effective_target", "group_manifest", "label_versions", "merged_known", "MIGRATIONS_SCRIPT",
    "parse_applied", "parse_scan", "read_deployed_image", "read_record", "read_record_database", "RECORD",
    "record_payload", "repo_digest_for", "rollback_verdict", "RUNTIME_STATE_SCRIPT", "RUNTIME_WRITE_SCRIPT",
    "unknown_migrations", "write_record",
]
