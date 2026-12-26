"""Give a stack DjangoLux's ``worker`` service (stack schema 5).

DjangoLux 1.16 runs its own tasks on its built-in queue with
``python manage.py dlux_worker``, in a ``worker`` service that takes over
everything ``celery`` did for DjangoLux: the ``pre_start`` init containers
(``dlux_reconcile``, then ``migrator``), ``DLUX_BOOT_GATE: apply``, the
read-write runtime mount and a place in ``COMPOSER_AGENT_RESTART_SERVICES``.
``celery`` stays, for the project's own tasks only.

``plan`` copies ``celery`` to ``worker`` with the project's extras (mounts,
environment anchors, networks), gives it the worker command, healthcheck and stop
grace period, and moves the init containers and the boot gate over. In
development it mirrors the ``compose.dev.yml`` celery override for ``worker``.
Files stamped 4 are restamped 5, the secrets file among them, also on a stack
whose compose.yml is already 5. An unstamped compose.yml is stamped 5 only when
nothing older is left in the stack (the packaged runtime, the maintenance page
Composer publishes, private stored files); otherwise it stays unstamped and the
result says why.

``migrate`` validates the merged configuration with ``docker compose config``
before writing anything and archives the originals under
``.xclude/composer-check/``. It recreates nothing: the next deploy starts
``worker``. Callers run it once the stack's DjangoLux has ``dlux_worker``
(``WORKER_FLOOR``); before that ``worker`` cannot start.
"""

from .celery_removal import _celery_plan, celery_removal_preview, retire_celery, without_celery
from .project_files import _sources, declared_dlux, DEV_OVERRIDE, runs_dlux_worker, WORKER_FLOOR
from .schema_stamps import DEV_WAITS_NOTE
from .service_entries import _inline_value, _KEY, _services, _span, _split_block, CELERY, WORKER, WorkerMigrationError
from .worker_service import migrate_compose, migrate_dev_override
from .worker_step import _plan, migrate, pending, preview

__all__ = [
    "_celery_plan", "_inline_value", "_KEY", "_plan", "_services", "_sources", "_span", "_split_block", "CELERY",
    "celery_removal_preview", "declared_dlux", "DEV_OVERRIDE", "DEV_WAITS_NOTE", "migrate", "migrate_compose",
    "migrate_dev_override", "pending", "preview", "retire_celery", "runs_dlux_worker", "without_celery", "WORKER",
    "WORKER_FLOOR", "WorkerMigrationError",
]
