"""Reads DjangoLux versions, from a command's output or the project's requirements, and says when the project is too old for the resident pair."""

import re
from pathlib import Path

from ..safe_files import read_stack_text

MINIMUM_DLUX_VERSION = (1, 5, 0)


def _dlux_readiness_warning(project_root: Path) -> tuple[str, bool]:
    declarations = []
    for path in (project_root / "requirements.txt", project_root / "pyproject.toml"):
        try:
            declarations.append(read_stack_text(path))
        except OSError:
            continue
    if not declarations:
        return (
            "No dependency manifest is present, so the DjangoLux 1.5.0+ bridge could not be "
            "verified from this directory.",
            False,
        )
    combined = "\n".join(declarations)
    matches = re.findall(
        r"django-lux(?:\[[^\]]+\])?\s*(?:==|>=|~=)\s*[\"']?(\d+)\.(\d+)(?:\.(\d+))?",
        combined,
        flags=re.IGNORECASE,
    )
    if matches:
        versions = [tuple(int(part or 0) for part in match) for match in matches]
        if max(versions) >= MINIMUM_DLUX_VERSION:
            return "", False
        return "DjangoLux 1.5.0 or newer is required for the typed local agent bridge.", True
    if re.search(r"django-lux", combined, flags=re.IGNORECASE):
        return "Could not verify that the declared DjangoLux dependency is 1.5.0 or newer.", True
    return "Could not find a DjangoLux dependency declaration to verify the local agent bridge.", True


class DluxVersion(tuple):
    """(major, minor, patch) that compares as that tuple and keeps the version as
    written (``label``: ``1.17.0b3``), so a message names a prerelease as it runs."""

    label = ""


def version_text(version) -> str:
    """``version`` as a message names it: its ``label`` when it has one, else dotted."""
    return getattr(version, "label", "") or ".".join(map(str, version))


def parse_dlux_version(text):
    """(major, minor, patch) parsed from a `dlux --version` line, or None.

    A ``DluxVersion``: its ``label`` keeps a pre-, post- or dev-release suffix.
    """
    match = re.search(
        r"(\d+)\.(\d+)(?:\.(\d+))?((?:a|b|rc)\d+)?(\.post\d+)?(\.dev\d+)?", str(text or "")
    )
    if not match:
        return None
    version = DluxVersion((int(match.group(1)), int(match.group(2)), int(match.group(3) or 0)))
    version.label = match.group(0)
    return version
