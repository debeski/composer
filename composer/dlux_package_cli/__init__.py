"""`composer dlux` — check, apply, or roll back an inline DjangoLux release.

The plumbing between the trigger file / agent command and the orchestration in
``dlux_package_update``. This is where the injected `restart` and `health_check`
become real Docker work: a scoped `docker compose restart` of the services that
run DjangoLux, followed by the same health wait `composer update` uses.

`dlux-updater` is deliberately *not* restarted here. It is the service being
retired (removed in DjangoLux v1.9.0), it is labelled
``org.dlux.restart: "protected"``, and restarting it mid-update is exactly the
loop this design removes.
"""

from .arguments import parse_dlux_update_args
from .availability import (
    availability_summary, build_availability_payload, installed_release, run_availability_check, write_availability,
)
from .channel_command import parse_dlux_channel_args, run_dlux_channel
from .image_version import _baked_version_probe, BAKED_VERSION_SCRIPT, read_baked_dlux, resident_baked_probe
from .stack_operations import _build_operations, _pre_update_backup, _restart_services, restarts_on_generation
from .update_command import _publish, run_dlux_update

__all__ = [
    "_baked_version_probe", "_build_operations", "_pre_update_backup", "_publish", "_restart_services",
    "availability_summary", "BAKED_VERSION_SCRIPT", "build_availability_payload", "installed_release",
    "parse_dlux_channel_args", "parse_dlux_update_args", "read_baked_dlux", "resident_baked_probe",
    "restarts_on_generation", "run_availability_check", "run_dlux_channel", "run_dlux_update", "write_availability",
]
