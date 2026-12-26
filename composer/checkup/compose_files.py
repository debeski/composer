"""Docker and Compose answer, the Compose files are there, Compose can read them, and they agree on one project name."""

import os
import re
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from ..agent_installer import version_text
from .findings import _result, FAIL, OK, WARN


class ComposeFilesMixin:
    """Findings about Docker, the Compose plugin and the Compose files as a whole."""

    def _ask_docker(self, question: List[str]) -> Tuple[bool, str, bool]:
        """``(answered, answer, too slow)``: a busy server is asked once more, with patience."""
        for patience in (10, 30):
            ok, out, err = self.run_command(question, timeout=patience)
            slow = not ok and err.startswith("Command timed out")
            if not slow:
                break
        return ok, out, slow

    def _check_docker(self) -> List[Dict[str, Any]]:
        results: List[Dict[str, Any]] = []
        ok, out, slow = self._ask_docker(["docker", "version", "--format", "{{.Server.Version}}"])
        if ok:
            results.append(_result(OK, "docker", f"Docker daemon reachable ({out.strip() or 'unknown'})."))
        else:
            results.append(
                _result(
                    FAIL,
                    "docker",
                    "Docker does not answer: its daemon is too busy or hangs." if slow
                    else "Docker is not available or the daemon is unreachable.",
                    fix="Look at the server's load and disk ('docker info' should answer at once), then run the check again."
                    if slow else "Install Docker and ensure the daemon is running.",
                )
            )
            return results
        ok, out, slow = self._ask_docker(["docker", "compose", "version", "--short"])
        if ok:
            results.append(self._compose_version_result(out))
        else:
            results.append(
                _result(
                    WARN,
                    "compose",
                    "Docker Compose does not answer: the server is too busy." if slow
                    else "Docker Compose plugin not detected; falling back to legacy docker-compose.",
                    fix="Run the check again when the server is less busy." if slow else "Install the Docker Compose plugin.",
                )
            )
        return results

    def _check_compose_files(self) -> Dict[str, Any]:
        missing = [f for f in self.active_compose_files if not os.path.exists(f)]
        if missing:
            return _result(
                FAIL,
                "compose-files",
                "Compose file(s) not found: " + ", ".join(missing),
                fix="Run from the project directory, or pass -f/--file.",
            )
        return _result(OK, "compose-files", "Compose file(s) present: " + ", ".join(self.active_compose_files))

    def _check_compose_parses(self) -> Dict[str, Any]:
        if self.discover_services(silent=True):
            return _result(
                OK,
                "compose-config",
                f"Compose config resolves ({len(self.services)} service(s)).",
            )
        return _result(
            FAIL,
            "compose-config",
            "Compose config does not resolve: " + self._compose_config_error(),
            fix="Fix the reported YAML/interpolation/network error; missing env vars are reported separately.",
        )

    _PROJECT_NAME = re.compile(r"""^name:[ \t]*["']?([^"'#\s]+)""", re.MULTILINE)

    def _check_project_name(self) -> Optional[Dict[str, Any]]:
        """Do the active Compose files agree on the project's ``name:``? Compose takes the last one.

        With ``-d``, a ``compose.dev.yml`` that keeps the scaffold's name starts a
        second project beside the deployed one: its own containers, fresh volumes
        and a second Docker-authority pair. None when they agree or name nothing.
        """
        names: Dict[str, str] = {}
        for name in self.active_compose_files:
            try:
                match = self._PROJECT_NAME.search(Path(name).read_text(encoding="utf-8", errors="replace"))
            except OSError:
                continue
            if match:
                names[name] = match.group(1)
        if len(set(names.values())) <= 1:
            return None
        listed = "; ".join(f"{name} names it {value}" for name, value in names.items())
        last = list(names.values())[-1]
        return _result(
            FAIL,
            "project-name",
            f"The active Compose files disagree on the project name ({listed}). Compose takes the last one, so "
            f"this would run project {last}: a second stack with its own containers and fresh volumes beside "
            "the deployed one.",
            fix="Give every Compose file the same top-level name: (the deployed project's), or remove name: from "
            "the override.",
            manual="give every Compose file the same top-level name: by hand",
        )

    def _compose_config_error(self) -> str:
        """Compose's own words for why the configuration does not resolve (its last lines)."""
        ok, out, err = self.run_docker_compose(["config", "--quiet"], timeout=30)
        lines = [line.strip() for line in str(err or out or "").splitlines() if line.strip()]
        if not ok and lines:
            return " ".join(lines[-3:])[:600]
        detail = (self.last_runtime_diagnostic or "").strip().splitlines()
        return detail[0] if detail else "docker compose config failed."

    # DjangoLux projects generated from the 1.8.0 scaffold run their runtime
    # reconcile and migrations as Compose init containers (`pre_start`), which
    # landed in Compose 5.3.0. An older plugin silently ignores the key, so the
    # stack would start with no migrations applied and every gated service
    # waiting forever — a check is the only way that surfaces before deploy.
    COMPOSE_INIT_CONTAINER_MIN = (5, 3, 0)

    @staticmethod
    def _parse_compose_version(raw):
        cleaned = str(raw or "").strip().lstrip("vV").split("-")[0].split("+")[0]
        parts = cleaned.split(".")[:3]
        if not parts or not parts[0]:
            return None
        try:
            numbers = [int(part) for part in parts]
        except ValueError:
            return None
        # Pad to three components: "5.3" means 5.3.0, but the bare tuple (5, 3)
        # compares as LESS than (5, 3, 0) and would be refused.
        return tuple(numbers + [0] * (3 - len(numbers)))

    def _compose_version_result(self, raw) -> Dict[str, Any]:
        version = self._parse_compose_version(raw)
        minimum = version_text(self.COMPOSE_INIT_CONTAINER_MIN)
        if version is None:
            return _result(
                WARN, "compose",
                f"Docker Compose present but its version could not be read "
                f"({str(raw).strip() or 'no output'}); {minimum}+ is required for "
                "DjangoLux init containers.",
            )
        shown = version_text(version)
        if version < self.COMPOSE_INIT_CONTAINER_MIN:
            return _result(
                FAIL, "compose",
                f"Docker Compose {shown} predates init containers (pre_start), which "
                f"DjangoLux projects use to run migrations before the stack starts. "
                f"On this version those steps are ignored and gated services never "
                f"start.",
                fix=f"Upgrade the Docker Compose plugin to {minimum} or newer.",
            )
        return _result(OK, "compose", f"Docker Compose {shown} present (init containers supported).")

    def _maintenance_compose_files(self) -> List[str]:
        return list(self.active_compose_files) or [
            c for c in ("compose.yml", "docker-compose.yml") if Path(c).is_file()
        ][:1]
