"""Removes services and proxy routes DjangoLux no longer has, with the original files archived and the result verified. Its Compose, staging and proxy validation steps serve the other migrations too."""

from .candidate_files import _archive_root, _project_file, _stage_candidate
from .compose_model import _compose_args, _compose_model, _run, _running_services
from .obsolete_services import remove_obsolete_services
from .proxy_validation import (
    _active_proxy_mounts, _validate_proxy_candidates, judge_proxy_file, NOT_JUDGED, proxy_validation_command,
)
from .service_blocks import defines_service, OBSOLETE_SERVICES, remove_obsolete_service_blocks, StackCleanupError

__all__ = [
    "_active_proxy_mounts", "_archive_root", "_compose_args", "_compose_model", "_project_file", "_run",
    "_running_services", "_stage_candidate", "_validate_proxy_candidates", "defines_service", "judge_proxy_file", "NOT_JUDGED",
    "OBSOLETE_SERVICES", "proxy_validation_command", "remove_obsolete_service_blocks", "remove_obsolete_services",
    "StackCleanupError",
]
