import json
import os
import re
import shutil
import stat
import subprocess
import tempfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, Mapping, Sequence

from . import safe_files
from .safe_files import read_stack_text
from .proxy_cleanup import (
    PROXY_ROUTE_FILES,
    inspect_legacy_proxy_routes,
    proxy_route_updates,
)


OBSOLETE_SERVICES = frozenset({"db-backup", "db_backup", "pgadmin"})


class StackCleanupError(RuntimeError):
    pass


def _services_section(contents: str) -> tuple[list[str], int, int, int]:
    lines = contents.splitlines(keepends=True)
    start = next(
        (
            index
            for index, line in enumerate(lines)
            if re.fullmatch(r"services:\s*(?:#.*)?(?:\r?\n)?", line)
        ),
        -1,
    )
    if start < 0:
        raise StackCleanupError("Could not find the top-level Compose services block.")

    end = len(lines)
    for index in range(start + 1, len(lines)):
        line = lines[index]
        if line.strip() and not line.lstrip().startswith("#") and not line[0].isspace():
            end = index
            break

    indents = []
    for line in lines[start + 1 : end]:
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        match = re.match(r"^( +)[A-Za-z0-9_.-]+:", line)
        if match:
            indents.append(len(match.group(1)))
    if not indents:
        return lines, start, end, 0
    return lines, start, end, min(indents)


def remove_obsolete_service_blocks(contents: str, services=None) -> tuple[str, set[str]]:
    """Strip whole service blocks. ``services`` defaults to OBSOLETE_SERVICES.

    Callers pass an explicit set for a removal that is conditional rather than
    unconditional — retiring `dlux-updater` is only correct once the project
    image ships a DjangoLux that hands its updates to Composer.
    """
    names = sorted(OBSOLETE_SERVICES if services is None else services)
    if not names:
        return contents, set()
    lines, section_start, section_end, service_indent = _services_section(contents)
    if not service_indent:
        return contents, set()

    targets: list[tuple[int, int, str]] = []
    header = re.compile(
        rf"^ {{{service_indent}}}({'|'.join(re.escape(name) for name in names)}):(?:\s.*)?(?:\r?\n)?$"
    )
    for index in range(section_start + 1, section_end):
        match = header.match(lines[index])
        if not match:
            continue
        block_end = index + 1
        while block_end < section_end:
            line = lines[block_end]
            if line.strip():
                indent = len(line) - len(line.lstrip())
                if indent <= service_indent and (
                    line.lstrip().startswith("#") or not line[0].isspace() or ":" in line
                ):
                    break
            block_end += 1
        targets.append((index, block_end, match.group(1)))

    if not targets:
        return contents, set()

    removed = {name for _, _, name in targets}
    skipped = {
        index
        for block_start, block_end, _ in targets
        for index in range(block_start, block_end)
    }
    return "".join(line for index, line in enumerate(lines) if index not in skipped), removed


def _top_level_mapping_keys(contents: str, section_name: str) -> set[str]:
    lines = contents.splitlines()
    header = next(
        (
            index
            for index, line in enumerate(lines)
            if re.fullmatch(rf"{re.escape(section_name)}:\s*(?:#.*)?", line)
        ),
        -1,
    )
    if header < 0:
        return set()
    section = []
    for line in lines[header + 1 :]:
        if line.strip() and not line.lstrip().startswith("#") and not line[0].isspace():
            break
        if line.strip() and not line.lstrip().startswith("#"):
            section.append(line)
    indents = [
        len(match.group(1))
        for line in section
        if (match := re.match(r"^( +)[A-Za-z0-9_.-]+:", line))
    ]
    if not indents:
        return set()
    indent = min(indents)
    return {
        match.group(1)
        for line in section
        if (
            match := re.match(
                rf"^ {{{indent}}}([A-Za-z0-9_.-]+):",
                line,
            )
        )
    }


def _archive_root(project_root: Path) -> Path:
    base = project_root / ".xclude" / "composer-check"
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    destination = base / stamp
    suffix = 1
    while destination.exists():
        suffix += 1
        destination = base / f"{stamp}-{suffix}"
    safe_files.make_stack_dirs(destination, project_root)
    return destination


def _project_file(project_root: Path, value: str) -> Path:
    path = Path(value)
    path = (path if path.is_absolute() else project_root / path).resolve()
    if not path.is_relative_to(project_root) or not path.is_file():
        raise StackCleanupError(
            f"The Compose file must exist inside the project directory: {value}"
        )
    return path


def _stage_candidate(source: Path, contents: str) -> Path:
    descriptor, temporary = tempfile.mkstemp(
        prefix=f".{source.name}.composer-check-",
        suffix=".tmp",
        dir=source.parent,
        text=True,
    )
    path = Path(temporary)
    try:
        # In the source's own line endings, as the source will be written.
        from .stack_schema import line_ending

        with os.fdopen(
            descriptor, "w", encoding="utf-8", errors="surrogateescape", newline=line_ending(source)
        ) as stream:
            stream.write(contents)
            stream.flush()
            os.fsync(stream.fileno())
        path.chmod(stat.S_IMODE(source.stat().st_mode))
        safe_files.keep_owner(path, safe_files.owner_for(source))
    except Exception:
        # A half-written copy of our own, on a disk that is probably full.
        path.unlink(missing_ok=True)
        raise
    return path


def _archive_staged(
    project_root: Path,
    staged: Mapping[Path, Path],
    archive_root: Path,
    directory: str,
) -> None:
    for source, candidate in staged.items():
        if not candidate.exists():
            continue
        relative = source.relative_to(project_root)
        destination = archive_root / directory / relative
        safe_files.make_stack_dirs(destination.parent, project_root)
        candidate.replace(destination)


def _compose_args(project_root: Path, compose_files: Sequence[Path], *action: str) -> list[str]:
    args = ["docker", "compose", "--project-directory", str(project_root)]
    for path in compose_files:
        args.extend(["-f", str(path)])
    args.extend(action)
    return args


def _run(
    command_runner,
    args: Sequence[str],
    project_root: Path,
    environment: Mapping[str, str] | None,
):
    try:
        return command_runner(
            list(args),
            cwd=str(project_root),
            check=False,
            capture_output=True,
            text=True,
            env=dict(environment) if environment is not None else None,
        )
    except OSError as exc:
        raise StackCleanupError(f"Could not execute {' '.join(args[:3])}: {exc}") from exc


def _compose_model(
    command_runner,
    project_root: Path,
    compose_files: Sequence[Path],
    environment: Mapping[str, str] | None,
    context: str,
) -> Dict[str, Any]:
    result = _run(
        command_runner,
        _compose_args(project_root, compose_files, "config", "--format", "json"),
        project_root,
        environment,
    )
    if result.returncode != 0:
        detail = str(result.stderr or "").strip()[:1000]
        suffix = f": {detail}" if detail else ""
        raise StackCleanupError(f"{context} failed docker compose config{suffix}")
    try:
        payload = json.loads(result.stdout or "")
    except (TypeError, ValueError) as exc:
        raise StackCleanupError(f"{context} returned invalid Compose JSON.") from exc
    if not isinstance(payload, dict):
        raise StackCleanupError(f"{context} returned an invalid Compose model.")
    return payload


def _declared_volumes(model: Mapping[str, Any]) -> Dict[str, str]:
    declared = model.get("volumes")
    if not isinstance(declared, dict):
        return {}
    result = {}
    for logical_name, definition in declared.items():
        runtime_name = definition.get("name") if isinstance(definition, dict) else ""
        result[str(logical_name)] = str(runtime_name or logical_name)
    return result


def _existing_docker_volumes(
    command_runner,
    project_root: Path,
    environment: Mapping[str, str] | None,
) -> set[str]:
    result = _run(
        command_runner,
        ["docker", "volume", "ls", "--format", "{{.Name}}"],
        project_root,
        environment,
    )
    if result.returncode != 0:
        detail = str(result.stderr or "").strip()[:1000]
        suffix = f": {detail}" if detail else ""
        raise StackCleanupError(f"Could not inspect Docker volumes{suffix}")
    return {line.strip() for line in str(result.stdout or "").splitlines() if line.strip()}


def _active_proxy_mounts(
    model: Mapping[str, Any],
    project_root: Path,
    proxy_updates: Mapping[Path, str],
) -> list[tuple[str, Path, str, str]]:
    services = model.get("services")
    if not isinstance(services, dict):
        return []
    kinds = {
        (project_root / relative).resolve(): kind
        for relative, kind in PROXY_ROUTE_FILES.items()
    }
    mounts = []
    for service_name in ("caddy", "nginx"):
        service = services.get(service_name)
        if not isinstance(service, dict):
            continue
        volumes = service.get("volumes")
        if not isinstance(volumes, list):
            continue
        for volume in volumes:
            if not isinstance(volume, dict) or volume.get("type") != "bind":
                continue
            source = Path(str(volume.get("source") or "")).resolve()
            target = str(volume.get("target") or "")
            if source in proxy_updates and source in kinds and target:
                mounts.append((service_name, source, target, kinds[source]))
    return mounts


#: ``docker run`` exits with these when Docker itself failed (125) or the
#: validator could not be run (126, 127), not when the proxy rejected the file.
DOCKER_RUN_ERRORS = {125: "Docker could not run the container", 126: "the validator could not be run",
                     127: "the validator was not found in the image"}
#: Said of a proxy file whose validation Docker did not run.
NOT_JUDGED = "the file itself was not judged"


_UNRESOLVED = re.compile(r'host not found in (?:upstream|resolver) "\[?([^"\]]+?)\]?(?::\d+)?"')
_VALIDATION_ROUNDS = 12


def _known_hosts(services: Mapping[str, Any], service: str) -> list[str]:
    """The names ``service`` can resolve in the running stack: every service, its aliases, and its ``extra_hosts``."""
    names = set(services)
    for spec in services.values():
        if not isinstance(spec, dict):
            continue
        names |= {str(spec[key]) for key in ("container_name", "hostname") if spec.get(key)}
        networks = spec.get("networks")
        for network in (networks.values() if isinstance(networks, dict) else ()):
            names |= {str(alias) for alias in (network or {}).get("aliases") or ()}
    extra = (services.get(service) or {}).get("extra_hosts") or ()
    names |= {str(entry) if isinstance(extra, dict) else re.split(r"[=:]", str(entry), maxsplit=1)[0] for entry in extra}
    return sorted(names)


def proxy_validation_command(
    model: Mapping[str, Any],
    service: str,
    candidate: Path,
    target: str,
    kind: str,
    pull: str = "missing",
    hosts: Sequence[str] = (),
) -> tuple[list[str], list[str]]:
    """``(argv, env keys)``: validate ``candidate`` in ``service``'s image, with no network.

    ``docker compose run`` gave the validator the service's networks and named
    volumes, so a repair on a stack that never started created them (a full
    address pool then made Caddy look like it rejected the file). This runs the
    image the model names with the service's existing bind mounts (their own
    read-only flags), its environment passed by key (the values stay out of the
    command line), every name the stack knows, and each of ``hosts``, resolving to
    127.0.0.1 (nginx resolves its upstreams at ``nginx -t``), and the candidate over ``target``. Nothing is
    created but the throwaway container. ``pull`` is Docker's ``--pull`` policy;
    a build-only proxy is never pulled.
    """
    services = model.get("services") if isinstance(model.get("services"), dict) else {}
    spec = services.get(service) if isinstance(services.get(service), dict) else {}
    image = str(spec.get("image") or "")
    if not image and spec.get("build") and model.get("name"):
        image, pull = f"{model['name']}-{service}".lower(), "never"
    if not image:
        raise StackCleanupError(f"The Compose model gives {service} no image to validate the proxy configuration in.")
    argv = ["docker", "run", "--rm", "--pull", pull, "--network", "none"]
    for name in dict.fromkeys([*_known_hosts(services, service), *hosts]):
        argv += ["--add-host", f"{name}:127.0.0.1"]
    for volume in spec.get("volumes") or []:
        if not isinstance(volume, dict) or volume.get("type") != "bind":
            continue
        source, mounted = str(volume.get("source") or ""), str(volume.get("target") or "")
        if not source or not mounted or mounted == target or not os.path.exists(source):
            continue
        mount = f"type=bind,source={source},target={mounted}"
        argv += ["--mount", mount + (",readonly" if volume.get("read_only") else "")]
    argv += ["-v", f"{candidate}:{target}:ro"]
    environment = spec.get("environment") if isinstance(spec.get("environment"), dict) else {}
    keys = sorted(str(key) for key, value in environment.items() if value is not None)
    for key in keys:
        argv += ["-e", key]
    if spec.get("user"):
        argv += ["--user", str(spec["user"])]
    entrypoint = spec.get("entrypoint")
    prefix: list[str] = []
    if isinstance(entrypoint, str) and entrypoint:
        entrypoint = entrypoint.split()
    if isinstance(entrypoint, list) and entrypoint:
        argv += ["--entrypoint", str(entrypoint[0])]
        prefix = [str(part) for part in entrypoint[1:]]
    argv.append(image)
    if kind == "caddy":
        argv += [*prefix, "caddy", "validate", "--config", target, "--adapter", "caddyfile"]
    else:
        argv += [*prefix, "nginx", "-t"]
    return argv, keys


def judge_proxy_file(
    run, model: Mapping[str, Any], service: str, candidate: Path, target: str, kind: str, pull: str = "missing",
) -> tuple[int, str, list[str]]:
    """``(exit code, what the proxy said, hosts outside the stack)`` for one proxy file.

    ``run(argv, env keys)`` returns ``(exit code, output)``. The validation has no network,
    so nginx cannot find a host outside the stack there; that says nothing about the file.
    Such a host is given an address and the file is read again, so a real fault still shows.
    """
    outside: list[str] = []
    while True:
        argv, keys = proxy_validation_command(model, service, candidate, target, kind, pull, outside)
        code, text = run(argv, keys)
        found = _UNRESOLVED.search(text) if code and kind == "nginx" else None
        if not found or found.group(1) in outside or len(outside) >= _VALIDATION_ROUNDS:
            return code, text, outside
        outside.append(found.group(1))


def _validate_proxy_candidates(
    command_runner,
    project_root: Path,
    compose_files: Sequence[Path],
    environment: Mapping[str, str] | None,
    mounts: Sequence[tuple[str, Path, str, str]],
    staged: Mapping[Path, Path],
    model: Mapping[str, Any] | None = None,
) -> list[str]:
    """Validate each staged proxy file in its service's image (``proxy_validation_command``).

    ``model`` is the candidate's resolved Compose model when the caller has it.
    """
    if not mounts:
        return []
    if model is None:
        model = _compose_model(command_runner, project_root, compose_files, environment, "Proxy validation")
    services = model.get("services") if isinstance(model.get("services"), dict) else {}
    validated = []
    for service, source, target, kind in mounts:
        candidate = staged[source]
        values = (services.get(service) or {}).get("environment") or {}

        def run(argv, keys):
            run_env = dict(environment) if environment is not None else dict(os.environ)
            run_env.update({key: str(values[key]) for key in keys})
            result = _run(command_runner, argv, project_root, run_env)
            return result.returncode, str(result.stderr or result.stdout or "").strip()

        code, said, _outside = judge_proxy_file(run, model, service, candidate, target, kind)
        if code != 0:
            detail = said[:1000]
            suffix = f": {detail}" if detail else ""
            docker = DOCKER_RUN_ERRORS.get(code)
            if docker:
                raise StackCleanupError(
                    f"Could not validate the {service} configuration ({docker}); {NOT_JUDGED}{suffix}"
                )
            raise StackCleanupError(
                f"{service} rejected the cleaned proxy configuration{suffix}"
            )
        validated.append(service)
    return sorted(set(validated))


def _running_services(
    command_runner,
    project_root: Path,
    compose_files: Sequence[Path],
    environment: Mapping[str, str] | None,
) -> set[str]:
    result = _run(
        command_runner,
        _compose_args(
            project_root,
            compose_files,
            "ps",
            "--services",
            "--status",
            "running",
        ),
        project_root,
        environment,
    )
    if result.returncode != 0:
        detail = str(result.stderr or "").strip()[:1000]
        suffix = f": {detail}" if detail else ""
        raise StackCleanupError(f"Could not inspect running proxy services{suffix}")
    return {line.strip() for line in str(result.stdout or "").splitlines() if line.strip()}


def _reload_proxies(
    command_runner,
    project_root: Path,
    compose_files: Sequence[Path],
    environment: Mapping[str, str] | None,
    mounts: Sequence[tuple[str, Path, str, str]],
    running: set[str],
) -> tuple[list[str], list[str]]:
    reloaded = []
    restarted = []
    for service, source, target, kind in mounts:
        if service not in running:
            continue
        template_backed_nginx = kind == "nginx" and (
            source.name.endswith(".template") or "/templates/" in target
        )
        if template_backed_nginx:
            action = ["restart", service]
        elif kind == "caddy":
            action = [
                "exec",
                "-T",
                service,
                "caddy",
                "reload",
                "--config",
                target,
                "--adapter",
                "caddyfile",
            ]
        else:
            action = ["exec", "-T", service, "nginx", "-s", "reload"]
        result = _run(
            command_runner,
            _compose_args(project_root, compose_files, *action),
            project_root,
            environment,
        )
        if result.returncode != 0:
            detail = str(result.stderr or result.stdout or "").strip()[:1000]
            suffix = f": {detail}" if detail else ""
            verb = "restart" if template_backed_nginx else "reload"
            raise StackCleanupError(f"Could not {verb} {service}{suffix}")
        if template_backed_nginx:
            verification = _run(
                command_runner,
                _compose_args(
                    project_root,
                    compose_files,
                    "exec",
                    "-T",
                    service,
                    "nginx",
                    "-t",
                ),
                project_root,
                environment,
            )
            if verification.returncode != 0:
                detail = str(
                    verification.stderr or verification.stdout or ""
                ).strip()[:1000]
                suffix = f": {detail}" if detail else ""
                raise StackCleanupError(
                    f"{service} failed its post-restart configuration check{suffix}"
                )
            restarted.append(service)
        else:
            reloaded.append(service)
    return sorted(set(reloaded)), sorted(set(restarted))


def remove_obsolete_services(
    project_dir: str,
    compose_files: Sequence[str],
    *,
    environment: Mapping[str, str] | None = None,
    command_runner=subprocess.run,
    services=None,
) -> Dict[str, Any]:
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
    proxy_updates, unsupported_proxy_files = proxy_route_updates(project_root, compose_files)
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
    from .stack_schema import read_only_files, read_only_message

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
        from . import compose_edit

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
        proxy_inspection["recognized"] + proxy_inspection["unsupported"]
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

    try:
        reloaded, restarted = _reload_proxies(
            command_runner,
            project_root,
            sources,
            environment,
            proxy_mounts,
            running_services,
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
