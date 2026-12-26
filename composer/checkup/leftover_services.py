"""Services and containers left from an older stack: obsolete ones the Compose files still define, and containers no Compose file defines any more. Finds them, and removes their containers; volumes are kept."""

from typing import Any, Dict, List, Optional

from .. import orphan_containers, stack_lifecycle
from ..stack_cleanup import OBSOLETE_SERVICES
from .findings import _result, FAIL, OK, WARN


class LeftoverServicesMixin:
    """Findings about obsolete services and orphan containers."""

    def _check_removed_services(self) -> Dict[str, Any]:
        present = sorted(OBSOLETE_SERVICES.intersection(self.services))
        if not present:
            return _result(OK, "removed-services", "No obsolete DLUX services detected.")
        return _result(
            WARN,
            "removed-services",
            "Obsolete DLUX service(s) detected: " + ", ".join(present) + ".",
            fix=(
                "Run './start.sh check --fix' to remove their Compose service definitions; "
                "named volumes and stored data are preserved."
            ),
        )

    def _find_orphan_containers(self) -> Optional[Dict[str, Any]]:
        """``orphan_containers.find`` for this stack, read without the runtime override; None when unreadable."""
        self._runtime_override_paused = True
        try:
            return orphan_containers.find(self.run_docker_compose, self.run_command)
        except Exception:
            return None
        finally:
            self._runtime_override_paused = False

    def _check_orphan_containers(self) -> Optional[Dict[str, Any]]:
        """WARN for this project's containers whose service no Compose file defines (E16, E28).

        None when the Compose files or Docker cannot be read: nothing is guessed.
        """
        self._orphan_containers = []
        found = self._find_orphan_containers()
        if found is None:
            return None
        orphans = found["orphans"]
        if not orphans:
            return _result(OK, "orphan-containers", "No container outside the Compose files.")
        self._orphan_containers = orphans
        many = len(orphans) > 1
        return _result(
            WARN,
            "orphan-containers",
            f"Container{'s' if many else ''} of project {found['project']} whose service no Compose file defines "
            f"any more: {orphan_containers.describe(orphans)}. {'They keep' if many else 'It keeps'} running beside "
            f"the stack, and './start.sh' leaves {'them' if many else 'it'} alone.",
            fix=(
                "Run './start.sh check --fix': it stops, disables the restart policy of, and removes "
                f"{'those containers' if many else 'that container'}. Volumes are kept."
            ),
            manual="docker stop <container>; docker update --restart=no <container>; docker rm <container> "
            "(without -v, so volumes are kept)",
        )

    def _remove_dropped(self, project: str, services: List[str]) -> Dict[str, Any]:
        """Stop and remove the containers of services the Compose files no longer define.

        Compose cannot name them any more, so they are found by the labels it gave
        them. ``docker rm`` without ``-v``: volumes are kept.
        """
        join = stack_lifecycle.join
        if not project:
            return _result(
                WARN, "fix:remove-services",
                f"{join(services)} left the Compose files, but the project name could not be read, so their "
                "containers were not looked for.",
            )
        found: Dict[str, List[str]] = {}
        failed: List[str] = []
        for service in services:
            ok, out, err = self.run_command(
                ["docker", "ps", "-aq", "--filter", f"label=com.docker.compose.project={project}",
                 "--filter", f"label=com.docker.compose.service={service}"],
                timeout=20,
            )
            if not ok:
                failed.append(f"{service} ({(err or out or 'docker ps failed').strip()[:200]})")
            elif out.split():
                found[service] = out.split()
        removed = []
        for service, containers in found.items():
            stopped, _out, stop_err = self.run_command(["docker", "stop", *containers], timeout=120)
            deleted, _out, rm_err = self.run_command(["docker", "rm", *containers], timeout=60)
            if stopped and deleted:
                removed.append(service)
            else:
                failed.append(f"{service} ({(rm_err or stop_err or 'docker rm failed').strip()[:200]})")
        if failed:
            return _result(
                FAIL, "fix:remove-services",
                f"{join(services)} left the Compose files, but Composer could not remove the containers of "
                f"{'; '.join(failed)}. They keep running outside the Compose files until they are removed; "
                "volumes are kept.",
            )
        if removed:
            return _result(
                OK, "fix:remove-services",
                f"Stopped and removed the containers of {join(removed)}: their definitions left the Compose "
                "files. Volumes are kept.",
            )
        return _result(
            OK, "fix:remove-services",
            f"{join(services)} left the Compose files and no container of {'it' if len(services) == 1 else 'them'} "
            "is left. Volumes are kept.",
        )

    def _remove_orphan_containers(self, orphans: List[Dict[str, str]]) -> Dict[str, Any]:
        """Stop, disable the restart of, and remove the containers ``orphan-containers`` found; volumes are kept."""
        removed, failed = orphan_containers.remove(self.run_command, orphans)
        if failed:
            return _result(
                FAIL, "fix:orphan-containers",
                "Could not remove " + "; ".join(failed)
                + (f" (removed {', '.join(removed)})" if removed else "")
                + ". Volumes are kept.",
                manual="docker stop <container>; docker update --restart=no <container>; docker rm <container>",
            )
        return _result(
            OK, "fix:orphan-containers",
            f"Stopped and removed {', '.join(removed)}: no Compose file defines {'it' if len(removed) == 1 else 'them'}. "
            "Volumes are kept.",
        )
