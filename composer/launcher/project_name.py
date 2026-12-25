"""Which Compose project the active files make, and whether an overlay would start a second stack beside the real one."""

import os
from pathlib import Path
from typing import List


def declared_project_name(path) -> str:
    """The top-level ``name:`` a Compose file declares, or "" (read without a YAML parser)."""
    import re

    try:
        text = Path(path).read_text(encoding="utf-8", errors="replace")
    except OSError:
        return ""
    match = re.search(r"^name:[ \t]*([^#\r\n]*)", text, re.MULTILINE)
    return match.group(1).strip().strip("'\"") if match else ""


def default_project_name(directory) -> str:
    """Compose's project name for a directory with no ``name:``: lower case, ``[a-z0-9_-]`` only."""
    import re

    return re.sub(r"[^a-z0-9_-]", "", Path(directory).resolve().name.lower())


def project_name_conflict(files: List[str], directory=".") -> str:
    """Why the active Compose files make another project than the first file alone, or "".

    The last ``name:`` wins in Compose, so an overlay naming another project
    starts a second stack beside the real one (fresh volumes, a second
    Docker-authority pair: R2-083).
    """
    if len(files) < 2 or os.environ.get("COMPOSE_PROJECT_NAME", "").strip():
        return ""
    base = declared_project_name(files[0]) or default_project_name(directory)
    for other in files[1:]:
        named = declared_project_name(other)
        if named and named != base:
            return (
                f"{other} names the Compose project '{named}', and {files[0]} makes it '{base}': Compose would "
                f"start a second stack, with its own volumes, beside the real one. Give {other} the same "
                f"`name: {base}`, or remove its `name:` line."
            )
    return ""
