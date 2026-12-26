"""Do start.sh and start.ps1 match the copies this Composer image carries?"""

from typing import Any, Dict, List

from .. import wrappers
from .findings import _result, OK, WARN


class LaunchWrappersMixin:
    """The wrapper:start.sh and wrapper:start.ps1 findings."""

    def _check_wrappers(self) -> List[Dict[str, Any]]:
        """Report drift between the project's launcher wrappers and this image.

        Composer owns start.sh/start.ps1 (see `composer/wrappers.py`), and the
        image it runs from carries the reference copies, so this is the one
        check that needs neither the stack up nor a network.
        """
        results: List[Dict[str, Any]] = []
        for entry in wrappers.inspect_wrappers("."):
            name = entry["name"]
            baked = entry["baked_version"]
            found = entry["version"]
            status = entry["status"]
            if status == wrappers.CURRENT:
                results.append(_result(OK, f"wrapper:{name}", f"{name} is at wrapper version {baked}."))
            elif status == wrappers.MISSING:
                results.append(
                    _result(
                        WARN,
                        f"wrapper:{name}",
                        f"{name} is absent; this project cannot be launched the way the others are.",
                        fix="Run './start.sh check --fix' to write the copy baked into this image.",
                    )
                )
            elif status == wrappers.UNVERSIONED:
                results.append(
                    _result(
                        WARN,
                        f"wrapper:{name}",
                        f"{name} predates wrapper versioning and differs from version {baked}.",
                        fix="Run './start.sh check --fix'; the current file is archived under .xclude/ first.",
                    )
                )
            elif status == wrappers.STALE:
                results.append(
                    _result(
                        WARN,
                        f"wrapper:{name}",
                        f"{name} is wrapper version {found}, this composer ships {baked}.",
                        fix="Run './start.sh check --fix' to update it.",
                    )
                )
            elif status == wrappers.MODIFIED:
                results.append(
                    _result(
                        WARN,
                        f"wrapper:{name}",
                        f"{name} declares wrapper version {found} but its contents do not match "
                        "what that version shipped — it has local edits.",
                        fix=(
                            "Diff it against /app/wrappers/ inside the composer image. "
                            "'./start.sh check --fix' replaces it, archiving your copy under .xclude/."
                        ),
                    )
                )
            elif status == wrappers.AHEAD:
                results.append(
                    _result(
                        WARN,
                        f"wrapper:{name}",
                        f"{name} is wrapper version {found}, newer than the {baked} this composer "
                        "ships — the image is behind, not the wrapper.",
                        fix="Run './start.sh update self'. Do not 'check --fix' this; it would downgrade the wrapper.",
                    )
                )
        return results
