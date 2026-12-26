"""Validates a proxy file in the proxy's own image, without a network, and loads it into the running proxy."""

import os
import re
from pathlib import Path
from typing import Any, Mapping, Sequence

from ..container_names import container_flags
from ..proxy_cleanup import PROXY_ROUTE_FILES
from .compose_model import _compose_args, _compose_model, _run
from .service_blocks import StackCleanupError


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
    limits: Sequence[str] = (),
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
    a build-only proxy is never pulled. ``limits`` are more options of ``docker run``.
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
        known = isinstance(volume, dict) and volume.get("known_to_docker")
        if not isinstance(volume, dict) or (volume.get("type") != "bind" and not known):
            continue
        source, mounted = str(volume.get("source") or ""), str(volume.get("target") or "")
        if not source or not mounted or mounted == target or not (known or os.path.exists(source)):
            continue
        mount = f"type={volume['type']},source={source},target={mounted}"
        argv += ["--mount", mount + (",readonly" if volume.get("read_only") else "")]
    argv += ["-v", f"{candidate}:{target}:ro"]
    argv += [*limits, *container_flags("proxy-check")]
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
    limits: Sequence[str] = (),
) -> tuple[int, str, list[str]]:
    """``(exit code, what the proxy said, hosts outside the stack)`` for one proxy file.

    ``run(argv, env keys)`` returns ``(exit code, output)``. The validation has no network,
    so nginx cannot find a host outside the stack there; that says nothing about the file.
    Such a host is given an address and the file is read again, so a real fault still shows.
    """
    outside: list[str] = []
    while True:
        argv, keys = proxy_validation_command(model, service, candidate, target, kind, pull, outside, limits)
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
