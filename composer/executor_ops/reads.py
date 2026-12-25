"""The agent's reads of Docker, cut to the fields it uses and shortened until each answer fits one frame."""

import os
from typing import Dict

from .. import executor_protocol as proto

SHORTENED_DIFF_NOTE = (
    "Diff shortened to fit the executor's reply: "
    "applying makes the whole change, not only the part shown."
)


def _fit_check_result(operation_id: str, report: Dict) -> Dict:
    """The ``deployment_check`` result, its repair diffs shortened until it fits a frame.

    Diffs are the part of the report that grows with the stack (each up to
    ``ops.MAX_DIFF_CHARS``), and a result over the frame limit cannot be sent at
    all. The longest diff gives way first, cut at a line end, and its repair's
    note says so. A report that still does not fit is answered by
    ``encode_result_frame`` with its size.
    """
    result = proto.build_result(operation_id, "succeeded")
    result["report"] = report
    repairs = [
        repair for repair in report.get("repairs") or []
        if isinstance(repair, dict) and isinstance(repair.get("diff"), str) and repair["diff"]
    ]
    while repairs:
        excess = proto.encoded_size(result) - proto.MAX_EXECUTOR_MESSAGE_BYTES
        if excess <= 0:
            break
        repair = max(repairs, key=lambda item: len(item["diff"]))
        note = str(repair.get("note") or "")
        if SHORTENED_DIFF_NOTE not in note:
            repair["note"] = f"{note}; {SHORTENED_DIFF_NOTE}" if note else SHORTENED_DIFF_NOTE
            continue
        kept = repair["diff"][: max(0, len(repair["diff"]) - excess)]
        repair["diff"] = kept[: kept.rfind("\n") + 1]
        if not repair["diff"]:
            repairs.remove(repair)
    return result


# How many RepoDigests an image read returns, and how long each may be.
_MAX_REPO_DIGESTS = 32
_MAX_REPO_DIGEST_CHARS = 300


def _compose_runtime(payload: Dict):
    """The runtime a read or check uses, or None when its file leaves the project."""
    from pathlib import Path
    from types import SimpleNamespace

    filename = payload.get("file") or None
    if filename and Path(filename).resolve().parent != Path.cwd().resolve():
        return None
    return SimpleNamespace(args=SimpleNamespace(file=filename, dev=payload.get("dev", False)))


def _read_services_state(operation_id: str, runtime) -> Dict:
    from ..ops import _service_states, _stack_launcher

    result = proto.build_result(operation_id, "succeeded")
    result["services"] = _service_states(_stack_launcher(runtime))
    return result


def _fit_logs_result(operation_id: str, text: str) -> Dict:
    """A ``logs_tail`` result whose oldest lines give way until it fits one frame.

    JSON escapes non-ASCII text to six bytes a character, so a tail that is under
    the character cap can still be over the frame limit.
    """
    result = proto.build_result(operation_id, "succeeded")
    result["logs"] = text
    while text:
        excess = proto.encoded_size(result) - proto.MAX_EXECUTOR_MESSAGE_BYTES
        if excess <= 0:
            break
        text = text[max(1, excess // 6 + 1):]
        newline = text.find("\n")
        text = text[newline + 1:] if newline >= 0 else ""
        result["logs"] = text
    return result


def _read_logs_tail(operation_id: str, runtime, payload: Dict) -> Dict:
    from ..ops import _read_logs, _service_states, _stack_launcher

    launcher = _stack_launcher(runtime)
    service = payload["service"]
    if service and service not in {row["name"] for row in _service_states(launcher)}:
        return proto.build_result(operation_id, "rejected", exit_code=2,
                                  detail=f"'{service}' is not a service of this deployment.")
    return _fit_logs_result(operation_id, _read_logs(launcher, service, payload["lines"]))


def _readable_images() -> set:
    """The images whose local digest the agent may ask for: the ones it checks."""
    return {
        value.strip()
        for value in (os.environ.get("WEB_IMAGE"), os.environ.get("COMPOSER_CHECK_IMAGE"))
        if value and value.strip()
    }


def _compose_images() -> set:
    from ..watcher import _compose_check_images

    try:
        return set(_compose_check_images(""))
    except Exception:
        return set()


def _read_image_digests(operation_id: str, image: str) -> Dict:
    from ..watcher import _docker_repo_digests

    if image not in _readable_images() and image not in _compose_images():
        return proto.build_result(operation_id, "rejected", exit_code=2,
                                  detail="That image is not one this deployment checks for updates.")
    digests = _docker_repo_digests(image)
    result = proto.build_result(operation_id, "succeeded")
    result["repo_digests"] = None if digests is None else [
        str(entry)[:_MAX_REPO_DIGEST_CHARS] for entry in digests[:_MAX_REPO_DIGESTS]
    ]
    return result


def _read_image_baked_dlux(operation_id: str, image: str) -> Dict:
    from ..dlux_package_cli import read_baked_dlux

    if image not in _readable_images() and image not in _compose_images():
        return proto.build_result(operation_id, "rejected", exit_code=2,
                                  detail="That image is not one this deployment checks for updates.")
    result = proto.build_result(operation_id, "succeeded")
    result["baked_dlux_version"] = read_baked_dlux(image)[:64]
    return result
