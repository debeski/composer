"""Names and labels of the containers Composer starts itself, such as ``decrees-composer-version-4f2a1c``.

Docker invents a name (``priceless_wescoff``) for one without, and nobody knows whose it is. The
wrappers name the deployer by the same rule. The random ending is what makes a name safe: two
commands may run at once, and Docker refuses one that is in use. Nothing looks a container up by
this name; Composer finds the stack's containers by Compose's labels. An image Compose built has
those too and hands them on to a container, so they are blanked here.
"""

import os
import re
import secrets
from pathlib import Path
from typing import List

_LONGEST_PROJECT = 40
_NOT_OF_THE_STACK = [
    "--label", "com.docker.compose.project=", "--label", "com.docker.compose.service=",
]


def declared_project_name(path) -> str:
    """The top-level ``name:`` a Compose file declares, or "" (read without a YAML parser)."""
    try:
        text = Path(path).read_text(encoding="utf-8", errors="replace")
    except OSError:
        return ""
    match = re.search(r"^name:[ \t]*([^#\r\n]*)", text, re.MULTILINE)
    return match.group(1).strip().strip("'\"") if match else ""


def default_project_name(directory) -> str:
    """Compose's project name for a directory with no ``name:``: lower case, ``[a-z0-9_-]`` only."""
    return re.sub(r"[^a-z0-9_-]", "", Path(directory).resolve().name.lower())


def _cleaned(name: str) -> str:
    return re.sub(r"[^a-z0-9_-]", "", name.lower()).lstrip("_-")[:_LONGEST_PROJECT]


def _project(directory) -> str:
    """The project as Compose names it, fit for a container's name; "" when its folder gives none."""
    names = [os.environ.get("COMPOSE_PROJECT_NAME", "")]
    names += [declared_project_name(Path(directory) / name) for name in ("compose.yml", "docker-compose.yml")]
    names.append(default_project_name(directory))
    return next((_cleaned(name) for name in names if "$" not in name and _cleaned(name)), "")


def container_flags(purpose: str, directory=".") -> List[str]:
    """Options of ``docker run``, before the image; ``purpose`` is a word of Composer's own, never an argument."""
    try:
        project = _project(directory)
    except OSError:  # the folder is gone
        project = ""
    name = "-".join(part for part in (project, "composer", purpose, secrets.token_hex(3)) if part)
    return ["--name", name, *_NOT_OF_THE_STACK]
