"""Lets a running proxy read its configuration file again, and knows which proxy still runs an older one."""

import hashlib
import json
import os
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from .. import maintenance_migration, stack_lifecycle
from ..proxy_cleanup import PROXY_ROUTE_FILES
from ..stack_cleanup import judge_proxy_file
from .proxy_files import _docker_failure, _proxy_complaint

# What Docker Desktop puts before a path of the machine it runs on.
_DESKTOP = "/host_mnt"


def as_it_runs(container: Dict[str, Any]) -> Dict[str, Any]:
    """A running container in the words of a Compose service: its image, mounts, variables, user, entrypoint and limits.

    A volume it may write is an empty folder here: the trial must not write to it.
    """
    config, host = container["Config"], container.get("HostConfig") or {}
    mounts = [mount for mount in container.get("Mounts") or [] if isinstance(mount, dict)]
    empty = [str(mount["Destination"]) for mount in mounts
             if mount.get("Type") == "tmpfs" or (mount.get("Type") == "volume" and mount.get("RW"))]
    return {
        "read_only": bool(host.get("ReadonlyRootfs")),
        "tmpfs": [*(f"{path}:{options}" if options else path for path, options in (host.get("Tmpfs") or {}).items()),
                  *(path for path in empty if path not in (host.get("Tmpfs") or {}))],
        "cap_add": host.get("CapAdd") or [],
        "cap_drop": host.get("CapDrop") or [],
        "security_opt": host.get("SecurityOpt") or [],
        "image": container["Image"],
        "environment": dict(entry.split("=", 1) for entry in config.get("Env") or [] if "=" in entry),
        "user": config.get("User") or "",
        "entrypoint": config.get("Entrypoint") or None,
        "extra_hosts": host.get("ExtraHosts") or [],
        # Docker has them already, whether this process can see them or not.
        "volumes": [
            {"type": "bind", "source": str(mount["Source"]).removeprefix(_DESKTOP), "target": mount["Destination"],
             "read_only": not mount.get("RW"), "known_to_docker": True}
            for mount in mounts if mount.get("Type") == "bind"
        ] + [
            {"type": "volume", "source": mount["Name"], "target": mount["Destination"], "read_only": True, "known_to_docker": True}
            for mount in mounts if mount.get("Type") == "volume" and mount.get("Name") and not mount.get("RW")
        ],
    }


def _limits(seen: Dict[str, Any]) -> List[str]:
    """What the container may not do, as options of ``docker run``: a log file on a read-only root stops a proxy, too."""
    options = ["--read-only"] if seen["read_only"] else []
    for key, option in (("tmpfs", "--tmpfs"), ("cap_add", "--cap-add"), ("cap_drop", "--cap-drop"), ("security_opt", "--security-opt")):
        for value in seen[key]:
            options += [option, str(value)]
    return options


def mounted_at(file: Path, volumes: List[Dict[str, Any]], spec: Optional[Dict[str, Any]]) -> str:
    """Where a container sees ``file``: mounted itself or in its folder, else where the Compose files mount it, if a mount is there."""
    for volume in volumes:
        source = Path(volume["source"]).resolve()
        if file == source or source in file.parents:
            return str(Path(volume["target"]) / file.relative_to(source)) if file != source else volume["target"]
    there = {volume["target"] for volume in volumes}
    for volume in (spec or {}).get("volumes") or []:
        if isinstance(volume, dict) and volume.get("target") in there and Path(str(volume.get("source") or "")).resolve() == file:
            return volume["target"]
    return ""


class ProxyReloadMixin:
    def _note_restarted(self, services) -> None:
        """A repair restarted these: the lifecycle step waits for them, and still recreates one whose definition changed."""
        self._fix_restarted = set(getattr(self, "_fix_restarted", None) or ()) | set(services)

    @staticmethod
    def _proxy_files(model) -> Dict[str, str]:
        """``{proxy: digest}`` of the project's configuration file for it. Its definition does not say when that changes.

        Not only for a mount of that one file: a stack may mount the whole folder.
        """
        services = (model or {}).get("services") or {}
        found: Dict[str, str] = {}
        for name, kind in sorted(PROXY_ROUTE_FILES.items()):
            if kind in services:
                try:
                    found[kind] = found.get(kind, "") + hashlib.sha256(Path(name).read_bytes()).hexdigest()
                except OSError:
                    continue
        return found

    def _note_loaded(self, services) -> None:
        """These proxies run their file as it is now."""
        now = self._proxy_files(self.compose_config_json()) if services else {}
        loaded = dict(getattr(self, "_fix_loaded", None) or {})
        loaded.update({name: now[name] for name in services if name in now})
        self._fix_loaded = loaded

    def _stale_proxies(self, baseline: Dict[str, Any], after: Dict[str, Any]) -> set:
        """Proxies whose file changed since they loaded it."""
        loaded = {**(baseline.get("proxy_files") or {}), **(getattr(self, "_fix_loaded", None) or {})}
        return {name for name, digest in self._proxy_files(after).items() if loaded.get(name, digest) != digest}

    def _takes_its_file(self, service: str) -> Tuple[Optional[bool], str]:
        """``(answer, why not)``: would the running ``service`` start again on its file as it is now?

        The file is tried in the proxy's own image with the mounts and variables its container has, not those the
        Compose files give the next one: an edit nobody deployed yet, a mount or a variable the file already uses, is
        missing there. None when Docker did not say.
        """
        digest = self._proxy_files({"services": {service: {}}}).get(service, "")
        known = self._fix_judged = getattr(self, "_fix_judged", None) or {}
        if (service, digest) not in known:
            known[service, digest] = self._try_its_file(service)
        return known[service, digest]

    def _try_its_file(self, service: str) -> Tuple[Optional[bool], str]:
        ok, out, err = self.run_docker_compose(["ps", "-q", service], timeout=15)
        containers = (out or "").split() if ok else []
        if not containers:
            return None, str(err or "").strip()[:300] or "it is not running"
        model = self.compose_config_json() or {}
        for container in containers:
            ok, out, err = self.run_command(["docker", "inspect", container], timeout=15)
            try:
                seen = as_it_runs(json.loads(out)[0]) if ok else None
            except (ValueError, LookupError, TypeError, AttributeError):
                seen = None
            if seen is None:
                return None, str(err or "").strip()[:300] or "its container could not be read"
            root = Path(".").resolve()
            binds = [mount for mount in seen["volumes"] if mount["type"] == "bind"]
            gone = [mount["source"] for mount in binds
                    if Path(mount["source"]).is_relative_to(root) and not os.path.exists(mount["source"])]
            if gone:
                return False, f"it mounts {gone[0]}, which is gone"
            targets = [(path, target) for path, kind in PROXY_ROUTE_FILES.items() if kind == service and path.is_file()
                       for target in [mounted_at(root / path, binds, (model.get("services") or {}).get(service))] if target]
            if not targets:
                return False, "it does not mount the file"

            def run(argv, keys):
                values = {key: seen["environment"][key] for key in keys}
                ok, out, err = self.run_command(argv, timeout=60, env={**os.environ, **values})
                return 0 if ok else 1, str(err or out or "").strip()

            as_running = {**model, "services": {**(model.get("services") or {}), service: seen}}
            for path, target in targets:
                code, text, _hosts = judge_proxy_file(
                    run, as_running, service, root / path, target, service, pull="never", limits=_limits(seen))
                if code:
                    failure = _docker_failure(text) or ("" if text else "no answer")
                    return (None, failure) if failure else (False, _proxy_complaint(text))
        return True, ""

    def _restart_proxies(self, services=None) -> Tuple[List[str], List[str], str]:
        """``(restarted, left, why not)``: let running proxies read their file, on the container and image they have.

        Never a recreate: that would also deploy an image pulled meanwhile. A container that would not start on the new
        file is left as it is, and the end of the run recreates it. ``services`` defaults to every running proxy with a
        file of the project, for the stored-files repair, which waits neither for the end of the run nor for
        ``--no-recreate``.
        """
        with self._deployment_environment():
            if services is None:
                live = {row["service"] for row in self._container_states() if row.get("state") in stack_lifecycle.LIVE_STATES}
                services = sorted(set(self._proxy_files(self.compose_config_json())) & live)
            restarted: List[str] = []
            outdated: List[str] = []
            troubles: List[str] = []
            for service in services:
                takes, why = self._takes_its_file(service)
                if takes is False:
                    outdated.append(service)
                    continue
                if takes:
                    ok, out, err = self.run_docker_compose(["restart", "--no-deps", service], timeout=120)
                    if ok:
                        restarted.append(service)
                        continue
                    why = (str(err or out or "").strip().splitlines() or ["no reason given"])[-1][:300]
                troubles.append(f"{service} still runs its old configuration: "
                                + ("it could not be restarted" if takes else "Docker could not try the new file in it first")
                                + f" ({why.rstrip('.')}). Run './start.sh restart {service}'.")
            self._note_loaded(restarted)
        self._note_restarted(restarted)
        self._fix_outdated = set(getattr(self, "_fix_outdated", None) or ()) | set(outdated)
        return restarted, [service for service in services if service not in restarted], " ".join(troubles)

    def _retire_page(self, on_old_definition) -> None:
        """Move the old maintenance page away, unless a running proxy of ``on_old_definition`` may still mount it."""
        if getattr(self, "_fix_retire_page", False) and not set(on_old_definition) & {"caddy", "nginx"}:
            maintenance_migration.retire_page(Path(".").resolve())
