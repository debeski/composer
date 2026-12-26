"""Removes the obsolete services and their proxy routes: checked before the write, verified after it, volumes kept."""

import shutil
import subprocess
from pathlib import Path
from typing import Any, Dict, Mapping, Sequence

from .. import safe_files
from ..proxy_cleanup import inspect_legacy_proxy_routes, proxy_route_updates
from ..safe_files import read_stack_text
from .candidate_files import _archive_root, _archive_staged, _project_file, _stage_candidate
from .compose_model import (
    _compose_args, _compose_model, _declared_volumes, _existing_docker_volumes, _run, _running_services,
)
from .proxy_validation import _active_proxy_mounts, _reload_proxies, _validate_proxy_candidates
from .service_blocks import (
    _top_level_mapping_keys, defines_service, OBSOLETE_SERVICES, remove_obsolete_service_blocks, StackCleanupError,
)


def remove_obsolete_services(
    project_dir: str,
    compose_files: Sequence[str],
    *,
    environment: Mapping[str, str] | None = None,
    command_runner=subprocess.run,
    services=None,
    takes_its_file=None,
) -> Dict[str, Any]:
    """``takes_its_file(proxy)`` says whether the running proxy can load the new file; one that cannot is left as it runs."""
    project_root = Path(project_dir).resolve()
    sources = [_project_file(project_root, value) for value in compose_files]
    originals: Dict[Path, str] = {}
    compose_updates: Dict[Path, str] = {}
    removed: set[str] = set()
    for source in sources:
        contents = read_stack_text(source)
        originals[source] = contents
        updated, file_removed = remove_obsolete_service_blocks(contents, services)
        if file_removed:
            compose_updates[source] = updated
            removed.update(file_removed)
    # A pgAdmin that stays, behind a profile, stays reachable.
    keeps_pgadmin = defines_service((compose_updates.get(source, originals[source]) for source in sources), "pgadmin")
    proxy_updates, unsupported_proxy_files = ({}, []) if keeps_pgadmin else proxy_route_updates(project_root, compose_files)
    if unsupported_proxy_files:
        raise StackCleanupError(
            "Refusing to rewrite unrecognized pgAdmin proxy routes: "
            + ", ".join(unsupported_proxy_files)
        )
    for path in proxy_updates:
        originals[path] = read_stack_text(path)
    updates = {**compose_updates, **proxy_updates}

    result: Dict[str, Any] = {
        "applied": False,
        "files": [str(path.relative_to(project_root)) for path in updates],
        "removed_services": sorted(removed),
        "proxy_files": sorted(
            str(path.relative_to(project_root)) for path in proxy_updates
        ),
        "backup_root": "",
        "container_cleanup_applied": False,
        "postflight_verified": False,
        "preserved_volumes": [],
        "proxy_candidates_validated": [],
        "proxy_services_reloaded": [],
        "proxy_services_restarted": [],
    }
    if not updates:
        return result
    from ..stack_schema import read_only_files, read_only_message

    blocked = read_only_files(updates)
    if blocked:
        # The candidate replaces the file by rename, which a read-only file does not stop.
        raise StackCleanupError(read_only_message(project_root, blocked))
    safe_files.ensure_utf8(updates)
    if not shutil.which("docker"):
        raise StackCleanupError("Docker is required to validate the cleaned Compose configuration.")

    probe = _run(
        command_runner,
        ["docker", "compose", "version"],
        project_root,
        environment,
    )
    if probe.returncode != 0:
        raise StackCleanupError("Docker Compose v2 is required to remove obsolete services.")

    original_model = _compose_model(
        command_runner,
        project_root,
        sources,
        environment,
        "Original configuration",
    )
    original_services = original_model.get("services")
    original_service_names = (
        set(original_services) if isinstance(original_services, dict) else set()
    )
    missing_original = sorted(removed - original_service_names)
    if missing_original:
        raise StackCleanupError(
            "The original Compose model does not contain: " + ", ".join(missing_original)
        )
    original_volumes = _declared_volumes(original_model)
    original_volume_declarations = set().union(
        *(
            _top_level_mapping_keys(originals[source], "volumes")
            for source in sources
        )
    )
    volumes_before = _existing_docker_volumes(
        command_runner,
        project_root,
        environment,
    )
    proxy_mounts = _active_proxy_mounts(
        original_model,
        project_root,
        proxy_updates,
    )

    staged: Dict[Path, Path] = {}
    try:
        for source, contents in updates.items():
            staged[source] = _stage_candidate(source, contents)
        candidate_files = [staged.get(source, source) for source in sources]
        candidate_model = _compose_model(
            command_runner,
            project_root,
            candidate_files,
            environment,
            "Cleaned candidate",
        )
        from .. import compose_edit

        dropped = OBSOLETE_SERVICES if services is None else set(services)
        compose_edit.compare(original_model, candidate_model, lambda change: (
            (change[0][0] in ("networks", "volumes") and len(change[0]) <= 2)
            or (change[0][0] == "services" and (change[0][1:2] or ("",))[0] in dropped)
            or change[0][2:3] == ("depends_on",)
        ))
        result["proxy_candidates_validated"] = _validate_proxy_candidates(
            command_runner,
            project_root,
            candidate_files,
            environment,
            proxy_mounts,
            staged,
            candidate_model,
        )
        running_services = (
            _running_services(
                command_runner,
                project_root,
                sources,
                environment,
            )
            if proxy_mounts
            else set()
        )
    except (OSError, StackCleanupError) as exc:
        archive = _archive_root(project_root)
        _archive_staged(project_root, staged, archive, "rejected")
        raise StackCleanupError(
            f"Could not validate the cleaned Compose configuration; no project files were changed: {exc}"
        ) from exc

    candidate_services = candidate_model.get("services")
    candidate_service_names = (
        set(candidate_services) if isinstance(candidate_services, dict) else set()
    )
    remaining = sorted(removed.intersection(candidate_service_names))
    candidate_volume_declarations = set().union(
        *(
            _top_level_mapping_keys(
                compose_updates.get(source, originals[source]),
                "volumes",
            )
            for source in sources
        )
    )
    missing_volume_declarations = sorted(
        original_volume_declarations - candidate_volume_declarations
    )
    if remaining or missing_volume_declarations:
        archive = _archive_root(project_root)
        _archive_staged(project_root, staged, archive, "rejected")
        details = []
        if remaining:
            details.append("obsolete services remain: " + ", ".join(remaining))
        if missing_volume_declarations:
            details.append(
                "named volume declarations would be removed: "
                + ", ".join(missing_volume_declarations)
            )
        raise StackCleanupError(
            "Cleaned candidate failed safety checks; no project files were changed: "
            + "; ".join(details)
        )

    archive = _archive_root(project_root)
    result["backup_root"] = str(archive)
    for source in updates:
        safe_files.archive_stack_file(
            source, archive / "original" / source.relative_to(project_root), root=project_root
        )

    if removed:
        try:
            cleanup = _run(
                command_runner,
                _compose_args(
                    project_root,
                    sources,
                    "rm",
                    "-s",
                    "-f",
                    *sorted(removed),
                ),
                project_root,
                environment,
            )
        except StackCleanupError:
            _archive_staged(project_root, staged, archive, "unapplied")
            raise
        if cleanup.returncode != 0:
            _archive_staged(project_root, staged, archive, "unapplied")
            detail = str(cleanup.stderr or cleanup.stdout or "").strip()[:1000]
            suffix = f": {detail}" if detail else ""
            raise StackCleanupError(
                f"Targeted obsolete-container removal failed; project files were not changed{suffix}"
            )
        result["container_cleanup_applied"] = True

    try:
        for source, candidate in staged.items():
            # In place, so each file stays the same file; the validated
            # candidate is then only a copy of what was written.
            safe_files.rewrite_stack_file(source, updates[source], root=project_root)
            candidate.unlink()
    except OSError as exc:
        _archive_staged(project_root, staged, archive, "unapplied")
        raise StackCleanupError(
            f"Could not replace every Compose file; originals are preserved under {archive}: {exc}"
        ) from exc

    try:
        post_model = _compose_model(
            command_runner,
            project_root,
            sources,
            environment,
            "Post-fix configuration",
        )
        post_services = post_model.get("services")
        post_service_names = set(post_services) if isinstance(post_services, dict) else set()
        remaining = sorted(removed.intersection(post_service_names))
        post_volume_declarations = set().union(
            *(
                _top_level_mapping_keys(
                    read_stack_text(source),
                    "volumes",
                )
                for source in sources
            )
        )
        missing_volume_declarations = sorted(
            original_volume_declarations - post_volume_declarations
        )
        volumes_after = _existing_docker_volumes(
            command_runner,
            project_root,
            environment,
        )
        proxy_inspection = inspect_legacy_proxy_routes(str(project_root), compose_files)
    except (OSError, StackCleanupError) as exc:
        raise StackCleanupError(
            f"Post-fix verification failed; restore from {archive}: {exc}"
        ) from exc
    expected_existing = set(original_volumes.values()).intersection(volumes_before)
    missing_runtime_volumes = sorted(expected_existing - volumes_after)
    remaining_proxy_files = (
        [] if keeps_pgadmin else proxy_inspection["recognized"] + proxy_inspection["unsupported"]
    )
    if (
        remaining
        or missing_volume_declarations
        or missing_runtime_volumes
        or remaining_proxy_files
    ):
        details = []
        if remaining:
            details.append("obsolete services remain: " + ", ".join(remaining))
        if missing_volume_declarations:
            details.append(
                "named volume declarations disappeared: "
                + ", ".join(missing_volume_declarations)
            )
        if missing_runtime_volumes:
            details.append(
                "existing Docker volumes disappeared: " + ", ".join(missing_runtime_volumes)
            )
        if remaining_proxy_files:
            details.append(
                "pgAdmin proxy routes remain: " + ", ".join(remaining_proxy_files)
            )
        raise StackCleanupError(
            "Post-fix verification failed; restore from "
            + str(archive)
            + ": "
            + "; ".join(details)
        )

    left = sorted(name for name in running_services & {mount[0] for mount in proxy_mounts}
                  if takes_its_file is not None and not takes_its_file(name))
    result["proxy_services_left"] = left
    try:
        reloaded, restarted = _reload_proxies(
            command_runner,
            project_root,
            sources,
            environment,
            proxy_mounts,
            running_services - set(left),
        )
        result["proxy_services_reloaded"] = reloaded
        result["proxy_services_restarted"] = restarted
    except StackCleanupError as exc:
        raise StackCleanupError(
            f"Post-fix proxy reload failed; restore from {archive}: {exc}"
        ) from exc

    result["applied"] = True
    result["postflight_verified"] = True
    result["preserved_volumes"] = sorted(expected_existing)
    return result
