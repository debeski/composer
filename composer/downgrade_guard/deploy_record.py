"""The record Composer keeps of the newest release deployed here: what it holds, how it is read and written, and when it describes another database."""

import json
from datetime import datetime, timezone
from pathlib import Path
from typing import Dict, Mapping, Optional

from .. import safe_files
from .release_versions import DIMENSIONS, newest

RECORD = Path(".xclude") / "composer-deploy" / "deployed.json"
#: What was deployed, beside which release it was (``write_record``).
IDENTITY_KEYS = ("image", "repo_digest", "image_id")
#: Where the database the record describes lives: ``{"volume", "created_at"}``.
DATABASE_KEY = "database"


def read_record(root: Path = Path(".")) -> Dict[str, str]:
    try:
        payload = json.loads((Path(root) / RECORD).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    if not isinstance(payload, dict):
        return {}
    return {key: str(payload[key]) for key, _ in DIMENSIONS if payload.get(key)}


def record_database(payload) -> Dict[str, str]:
    """``{"volume", "created_at"}`` a record names for its database, or {} (an older record)."""
    value = payload.get(DATABASE_KEY) if isinstance(payload, dict) else None
    if not isinstance(value, dict) or not (value.get("volume") and value.get("created_at")):
        return {}
    return {"volume": str(value["volume"]), "created_at": str(value["created_at"])}


def read_record_database(root: Path = Path(".")) -> Dict[str, str]:
    try:
        payload = json.loads((Path(root) / RECORD).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return record_database(payload)


def stale_note(where: str, why: str, compared: bool) -> str:
    """What the run says about a record that names another database."""
    tail = (
        "The database's own migrations were compared with the target image instead."
        if compared else
        "This database's own migrations could not be read either, so nothing older is refused on its account."
    )
    return f"The deploy record {where} is not compared: {why}. {tail} This deploy's `up` replaces the record."


def stale_database(recorded: Mapping[str, str], current: Optional[Mapping[str, str]]) -> str:
    """Why a record describes another database than the stack has now, or "".

    ``current`` is None when the stack's database cannot be identified (no named
    Postgres volume, Docker did not answer): the record then counts, as one
    without a database field does.
    """
    if not recorded or current is None:
        return ""
    where = f"the database volume {recorded['volume']} created {recorded['created_at']}"
    if not current:
        return f"{where} no longer exists"
    if dict(current) == dict(recorded):
        return ""
    return f"it names {where}, and this stack's is {current['volume']} created {current['created_at']}"


def read_deployed_image(root: Path = Path(".")) -> Dict[str, str]:
    """``image``, ``repo_digest`` and ``image_id`` of the last deploy, where recorded."""
    try:
        payload = json.loads((Path(root) / RECORD).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    if not isinstance(payload, dict):
        return {}
    return {key: str(payload[key]) for key in IDENTITY_KEYS if payload.get(key)}


def repo_digest_for(image: str, repo_digests) -> str:
    """The ``repo@sha256:…`` entry of ``RepoDigests`` that belongs to ``image``'s repository.

    Docker records Hub images as ``docker.io/[library/]name``; a local build has
    none. An entry for another repository is never taken, so the rollback target
    is the repository the stack names, or nothing.
    """
    def canonical(repository: str) -> str:
        for prefix in ("docker.io/library/", "docker.io/", "index.docker.io/"):
            if repository.startswith(prefix):
                repository = repository[len(prefix):]
                break
        return repository[len("library/"):] if repository.startswith("library/") else repository

    name = str(image or "").split("@", 1)[0]
    last = name.rsplit("/", 1)[-1]
    repository = name.rsplit(":", 1)[0] if ":" in last else name
    for entry in repo_digests or []:
        entry = str(entry)
        if "@sha256:" in entry and canonical(entry.split("@", 1)[0]) == canonical(repository):
            return entry
    return ""


def write_record(
    target: Mapping[str, str], image: str, *, replace: bool, root: Path = Path("."),
    identity: Optional[Mapping[str, str]] = None, database: Optional[Mapping[str, str]] = None,
) -> Optional[str]:
    """Remember the newest release deployed here; ``replace`` after a forced deploy.

    ``identity`` is what was actually deployed (``repo_digest``, ``image_id``):
    an exact rollback target and audit trail even after the tag moves. It records,
    it does not protect: whoever pushes the tag chooses what the next pull gets.
    ``database`` is the Postgres volume that release migrated.

    Returns why the record could not be written, or None.
    """
    identity = {key: str(value) for key, value in (identity or {}).items() if key in IDENTITY_KEYS and value}
    values = dict(target) if replace else newest(read_record(root), target)
    if not values and not replace and not identity:
        return None
    payload = record_payload(values, image, identity, database)
    path = Path(root) / RECORD
    try:
        safe_files.make_stack_dirs(path.parent, root)
        safe_files.rewrite_stack_file(path, json.dumps(payload, indent=2) + "\n", root=root, newline="\n")
    except OSError as exc:
        return exc.strerror or str(exc)
    return None


def record_payload(
    values: Mapping[str, str], image: str, identity: Optional[Mapping[str, str]] = None,
    database: Optional[Mapping[str, str]] = None,
) -> Dict[str, object]:
    payload: Dict[str, object] = {key: values[key] for key, _ in DIMENSIONS if key in values}
    payload["image"] = image
    payload.update({key: str(value) for key, value in (identity or {}).items() if key in IDENTITY_KEYS and value})
    database = record_database({DATABASE_KEY: dict(database or {})})
    if database:
        payload[DATABASE_KEY] = database
    payload["recorded_at"] = datetime.now(timezone.utc).isoformat(timespec="seconds")
    return payload


def record_warning(reason: str, runtime_reason: str = "") -> str:
    where = f"Could not write {RECORD} ({reason})"
    if runtime_reason:
        where += f" or its copy on the DjangoLux runtime volume ({runtime_reason})"
    return (
        f"{where}. The downgrade guard now relies on the app containers' image labels "
        "alone, and a `down` removes those, so an older image deployed after it would "
        "not be refused. Give the deploying user write access to the deploy root's "
        ".xclude/ directory."
    )
