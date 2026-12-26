"""Which Compose project the active files make, and whether an overlay would start a second stack beside the real one."""

import os
from typing import List

from ..container_names import declared_project_name, default_project_name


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
