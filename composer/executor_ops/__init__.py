"""The executor's real operation handler.

Runs ``restart`` / ``recovery_deploy`` with Docker authority, mirroring the
agent's existing child-op invocation exactly — only the process performing it
moves. Restart re-enforces the protected/allowlist policy here (the executor is
the authority; it never trusts the agent to have checked).

``dlux_package_apply`` / ``dlux_package_rollback`` are the inline DjangoLux swap.
They run entirely offline: the agent staged the wheel on the runtime volume and
sent the digest it must hash to (see composer/dlux_package_stage.py).
"""

from .child_process import _run
from .dispatch import default_operation_handler
from .reads import SHORTENED_DIFF_NOTE
from .service_control import _restart_policy, _run_recreate, _run_service_lifecycle
from .updates import _AGENT_UPDATE_SCRIPT, _run_agent_update, _run_check_fix, _run_recovery

__all__ = [
    "_AGENT_UPDATE_SCRIPT", "_restart_policy", "_run", "_run_agent_update", "_run_check_fix", "_run_recovery",
    "_run_recreate", "_run_service_lifecycle", "default_operation_handler", "SHORTENED_DIFF_NOTE",
]
