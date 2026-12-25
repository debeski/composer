"""Named operations DjangoLux asks the resident Composer to perform.

DjangoLux's Operations card writes `state/ops-request.json` naming ONE operation
from ``HANDLERS`` below; this module performs it and publishes
`state/ops-result.json` plus `ops-request.json.ack`, both carrying the request's
token so a stale document can never be read as the current answer. The shape is
the package-update handoff's, for the same reason: it already survives
restarts, crashes and a request nobody is left to answer.

Phase 1 is read-only. An operation that is not in ``HANDLERS`` is refused with a
message rather than attempted, and nothing here takes an argument from the
request beyond the operation's own name — the request cannot carry a command,
a path or a flag, so there is nothing for a compromised database to smuggle
through. See the Operations Centre plan in the DjangoLux repository.
"""

from .deployment_check import _dry_run_repairs, _run_check, _run_check_local, compose_digest
from .documents import _atomic_json, _trim, MAX_DIFF_CHARS, MAX_FINDINGS
from .logs import _read_logs, _tail_logs, LOGS_RETRY_DELAY, MAX_LOG_CHARS
from .resident_composer import _check_resident, _update_resident_pair
from .responder import HANDLERS, OpsResponder
from .services import _parse_ps, _service_states, _service_table, _stack_launcher
from .settings_repairs import _celery_env_repair, _dlux_key_repair, _relay_env_repair, _signin_env_repair
from .stack_repairs import _composer_pin_repair, _redis_repairs, _stack_owner_repair

__all__ = [
    "_atomic_json", "_celery_env_repair", "_check_resident", "_composer_pin_repair", "_dlux_key_repair",
    "_dry_run_repairs", "_parse_ps", "_read_logs", "_redis_repairs", "_relay_env_repair", "_run_check",
    "_run_check_local", "_service_states", "_service_table", "_signin_env_repair", "_stack_launcher",
    "_stack_owner_repair", "_tail_logs", "_trim", "_update_resident_pair", "compose_digest", "HANDLERS",
    "LOGS_RETRY_DELAY", "MAX_DIFF_CHARS", "MAX_FINDINGS", "MAX_LOG_CHARS", "OpsResponder",
]
