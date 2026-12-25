"""Resident, trigger-driven updater loop for `composer agent watch`.

Composer stays a one-shot tool: this loop is a thin supervisor that watches a
trigger file and, on each new request, shells the existing `composer update`
pipeline (pull + version gate + recreate + health + post_start). Running the
update in a child process keeps all one-shot behavior (including per-run state
and exit codes) intact — no refactor of the launcher's run path.

Contract:
- Trigger file: JSON with a ``token`` field (any string), or any file (its
  ``mtime`` becomes the token). A changed token means "please update".
- Ack file: ``<trigger>.ack`` records the last processed token + child exit
  code + timestamp, so a request is processed once and survives a restart of
  the watcher container.
- Deploy status: the child writes ``COMPOSER_STATUS_FILE`` throughout the run.
  If the child exits non-zero before publishing ``failed``, the watcher writes
  that terminal state itself so downstream maintenance cannot remain stuck.
"""

from .agent_check import run_agent_check
from .availability import _docker_repo_digests, _write_availability_payload, check_availability
from .failure_status import _append_terminal_failure, _describes_request
from .release_label import _release_manifest_from_label
from .runtime import run_watch, WatchRuntime
from .scheduled_checks import LOCAL_DIGEST_PROBE_SECONDS
from .trigger_files import _write_ack
from .watched_images import _compose_check_images

__all__ = [
    "_append_terminal_failure", "_compose_check_images", "_describes_request", "_docker_repo_digests",
    "_release_manifest_from_label", "_write_ack", "_write_availability_payload", "check_availability",
    "LOCAL_DIGEST_PROBE_SECONDS", "run_agent_check", "run_watch", "WatchRuntime",
]
