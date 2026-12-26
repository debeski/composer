"""The PyPI Trusted Publisher check on a downloaded wheel, and telling a rejected attestation from a check that could not run."""

from __future__ import annotations

import importlib.util
import subprocess
import sys
import time

from ..agent_protocol import redact_text
from .pypi_reads import GAVE_UP, pause, ReleaseCandidate, ReleaseSourceError, RETRY_DELAYS, Say

PYPI_PROJECT_REPOSITORY = "https://github.com/debeski/django-lux"


def verify_attestation(candidate: ReleaseCandidate, wheel=None, *, runner=subprocess.run,
                       sleep=time.sleep, attempts=len(RETRY_DELAYS) + 1, say: Say = None) -> None:
    """Refuse the artifact unless PyPI's Trusted Publisher attestation checks out.

    ``wheel`` is the downloaded file, already matched to PyPI's SHA-256: the
    verifier then fetches only the provenance, not the wheel a second time over a
    link that may be slow. Without it the verifier downloads ``candidate.url``.
    A check that could not run is tried again; an invalid attestation is final.

    Fails closed: a missing verifier is a refusal, never a pass.
    """
    if importlib.util.find_spec("pypi_attestations") is None:
        raise ReleaseSourceError(
            "PyPI attestation verification is unavailable in this Composer image; "
            "refusing to install an unverified DjangoLux wheel."
        )
    target = str(wheel) if wheel else candidate.url
    message = ""
    for attempt in range(max(1, attempts)):
        if attempt:
            pause(RETRY_DELAYS[min(attempt, len(RETRY_DELAYS)) - 1], message.removesuffix(GAVE_UP).rstrip("."), sleep=sleep, say=say)
        try:
            completed = runner(
                [
                    sys.executable, "-m", "pypi_attestations", "verify", "pypi",
                    "--repository", PYPI_PROJECT_REPOSITORY, target,
                ],
                check=False, capture_output=True, text=True, timeout=120,
            )
        except subprocess.TimeoutExpired:
            message = "Could not check the wheel's PyPI attestation: the verifier did not finish in time."
            continue
        except Exception as exc:
            raise ReleaseSourceError("Could not verify the wheel's PyPI attestation.") from exc
        if completed.returncode == 0:
            return
        message = attestation_failure(completed.stderr)
        if attestation_rejected(completed.stderr):
            break
    raise ReleaseSourceError(message)


#: Verifier messages that judge the attestation itself. Anything else (a download
#: or PyPI lookup that failed, a crash) means the check could not run.
ATTESTATION_VERDICTS = (
    "verification failed",
    "provenance for file",
    "invalid provenance",
    "invalid attestation",
    "couldn't find attestations",
    "could not find the artifact",
)


def attestation_failure(stderr) -> str:
    """The refusal for a failed ``pypi_attestations verify``, with the verifier's reason.

    Both outcomes refuse the wheel; they differ in what an operator should do. A
    rejected attestation is a security failure, a check that could not run (the
    wheel or PyPI's provenance did not download) is worth retrying.
    """
    reason = _last_line(stderr)
    suffix = f" ({reason})" if reason else ""
    if attestation_rejected(stderr):
        return f"The wheel's PyPI Trusted Publisher attestation is invalid{suffix}."
    return f"Could not check the wheel's PyPI attestation{suffix}{GAVE_UP}"


def _last_line(text) -> str:
    lines = [line.strip() for line in str(text or "").splitlines() if line.strip()]
    return redact_text(lines[-1])[:300] if lines else ""


def attestation_rejected(stderr) -> bool:
    """Did the verifier judge the attestation (rather than fail to run)?"""
    return any(marker in _last_line(stderr).lower() for marker in ATTESTATION_VERDICTS)
