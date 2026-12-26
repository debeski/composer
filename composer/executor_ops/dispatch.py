"""From a validated request to its result: the update policy's refusal first, then the one function that performs the operation."""

from typing import Dict

from .. import executor_protocol as proto, update_policy
from .reads import (
    _compose_runtime, _fit_check_result, _read_image_baked_dlux, _read_image_digests, _read_logs_tail,
    _read_services_state,
)
from .service_control import _run_recreate, _run_restart, _run_service_lifecycle
from .updates import (
    _run_agent_update, _run_check_fix, _run_dlux_package_apply, _run_dlux_package_rollback, _run_recovery,
)

#: Executor ops the deployment update policy can refuse, and what each one is.
#: The executor is the Docker authority, so it refuses on its own reading of the
#: policy even when the agent asking it has been compromised.
_POLICY_OPS = {
    "recovery_deploy": update_policy.IMAGE_UPDATE,
    "agent_update": update_policy.COMPOSER_UPDATE,
    "dlux_package_apply": update_policy.INLINE_UPDATE,
}


def _policy_refusal(op: str) -> str:
    kind = _POLICY_OPS.get(op)
    if kind and not update_policy.allows(kind):
        return update_policy.refusal(kind)
    return ""


def default_operation_handler(request: Dict) -> Dict:
    """Map a validated executor request to a redacted typed result."""
    operation_id = request["operation_id"]
    op = request["op"]
    payload = request.get("payload", {})
    if op == "image_digests":
        return _read_image_digests(operation_id, payload["image"])
    if op == "image_baked_dlux":
        return _read_image_baked_dlux(operation_id, payload["image"])
    if op in ("deployment_check", "services_state", "logs_tail"):
        runtime = _compose_runtime(payload)
        if runtime is None:
            return proto.build_result(operation_id, "rejected", exit_code=2,
                                      detail="Compose file must stay within the project directory.")
        if op == "services_state":
            return _read_services_state(operation_id, runtime)
        if op == "logs_tail":
            return _read_logs_tail(operation_id, runtime, payload)
        from ..ops import _run_check_local

        return _fit_check_result(operation_id, _run_check_local(runtime))
    refused = _policy_refusal(op)
    if refused:
        return proto.build_result(operation_id, "rejected", exit_code=update_policy.REFUSED_EXIT, detail=refused)
    if op in ("start", "stop"):
        exit_code, detail = _run_service_lifecycle(operation_id, payload["service"], op)
    elif op == "restart":
        exit_code, detail = _run_restart(operation_id, payload.get("service", ""))
    elif op == "recreate":
        exit_code, detail = _run_recreate(operation_id, payload.get("service", ""))
    elif op == "recovery_deploy":
        exit_code, detail = _run_recovery(operation_id, bool(payload.get("force")))
    elif op == "dlux_package_apply":
        exit_code, detail = _run_dlux_package_apply(operation_id, payload)
    elif op == "dlux_package_rollback":
        exit_code, detail = _run_dlux_package_rollback(operation_id)
    elif op == "check_fix":
        exit_code, detail = _run_check_fix(operation_id, payload)
    elif op == "agent_update":
        exit_code, detail = _run_agent_update(operation_id, payload)
    else:  # unreachable: validate_executor_request already rejected unknown ops
        return proto.build_result(operation_id, "rejected", exit_code=2, detail=f"Unsupported op: {op}")
    # An agent from before this code reads it as a failure, as it read 1.
    done = (0, proto.FINDINGS_REMAIN) if op == "check_fix" else (0,)
    state = "succeeded" if exit_code in done else "failed"
    return proto.build_result(operation_id, state, exit_code=exit_code, detail=detail)
