"""The commands that change containers and images: up, restart, recreate, down, pull and the build cache."""

import os
from typing import List, Tuple

from ..service_selection import scoped_service_list


class ContainerOperationsMixin:
    """Starts, restarts, recreates, stops and pulls services."""

    def launch_containers(self) -> Tuple[bool, str, str]:
        if not os.path.exists("Dockerfile") and os.path.exists("dockerfile"):
            try:
                os.rename("dockerfile", "Dockerfile")
            except OSError:
                pass

        self.last_progress_text = ""
        self.last_progress_label = ""
        # `up` pulls whatever is missing, so it gets the same bar.
        self.pull_progress.reset()
        up_args = ["up", "-d"]
        if self.build_images:
            up_args.append("--build")
        # A named scope limits the recreate to those services (Compose recreates
        # each only if its image/config changed and starts its dependencies).
        scoped = scoped_service_list(self.up_service)
        if scoped:
            up_args.extend(scoped)
        elif getattr(self, "exclude_services", None):
            if not self.services:
                return False, "", (
                    "No compose services remain after COMPOSER_EXCLUDE_SERVICES; "
                    "refusing to run an unscoped compose up."
                )
            up_args.extend(self.services)
        return self.run_docker_compose_streaming(
            up_args,
            progress_callback=lambda line: self.emit_pull_progress("Compose", line),
        )

    def restart_containers(self) -> Tuple[bool, str, str]:
        self.last_progress_text = ""
        self.last_progress_label = ""
        restart_args = ["restart"]
        if isinstance(self.restart_service, str):
            restart_args.append(self.restart_service)
        elif getattr(self, "restart_services", None):
            restart_args.extend(self.restart_services)
        elif getattr(self, "exclude_services", None):
            if not self.services:
                return False, "", (
                    "No compose services remain after COMPOSER_EXCLUDE_SERVICES; "
                    "refusing to run an unscoped compose restart."
                )
            restart_args.extend(self.services)
        return self.run_docker_compose_streaming(
            restart_args,
            progress_callback=lambda line: self.emit_progress("Restart", line),
        )

    def recreate_containers(self, services: List[str]) -> Tuple[bool, str, str]:
        """Recreate the named services, so Compose runs their `pre_start` steps.

        `restart` reuses the existing container and Compose skips its lifecycle
        hooks, which is how a DjangoLux release carrying migrations reached a
        stack where nothing applied them.
        """
        self.last_progress_text = ""
        self.last_progress_label = ""
        if not services:
            return True, "", ""
        # A recreate runs the app image's entrypoint gate like any `up`.
        prepare = getattr(self, "prepare_app_data", None)
        if prepare is not None:
            ready, note = prepare(list(services))
            if not ready:
                return False, "", note
            if note:
                print(f"🔐 {note}")
        return self.run_docker_compose_streaming(
            ["up", "-d", "--no-deps", "--force-recreate", *services],
            progress_callback=lambda line: self.emit_progress("Recreate", line),
        )

    def down_containers(self) -> Tuple[bool, str]:
        services = list(getattr(self, "down_services", []) or [])
        if services:
            ok, _, err = self.run_docker_compose(["stop", *services])
            return ok, err
        down_args = ["down"]
        # --purge implies volume removal even when -v is omitted.
        if self.down_volumes or self.purge:
            down_args.append("-v")
        if self.purge:
            # Remove locally built (untagged) images and any orphaned containers
            # for this compose. Networks are already removed by `down` itself.
            down_args.extend(["--rmi", "local", "--remove-orphans"])
        ok, _, err = self.run_docker_compose(down_args)
        return ok, err

    def prune_build_cache(self) -> Tuple[bool, str]:
        # BuildKit cache cannot be scoped to a single compose project, so prune
        # only dangling/unreferenced cache layers (safe for other projects).
        success, _, err = self.run_command(
            ["docker", "builder", "prune", "-f"],
            timeout=120,
        )
        return success, err

    def pull_images(self) -> Tuple[bool, str, str]:
        pull_args = ["pull"]
        scoped = scoped_service_list(self.pull_service)
        if scoped:
            pull_args.extend(scoped)
        elif getattr(self, "exclude_services", None):
            if not self.services and not self.discover_services(silent=True):
                return False, "", self.last_runtime_diagnostic
            if not self.services:
                return False, "", (
                    "No compose services remain after COMPOSER_EXCLUDE_SERVICES; "
                    "refusing to run an unscoped compose pull."
                )
            pull_args.extend(self.services)
        self.last_progress_text = ""
        self.last_progress_label = ""
        self.pull_progress.reset()
        return self.run_docker_compose_streaming(
            pull_args,
            progress_callback=lambda line: self.emit_pull_progress("Pull", line),
        )
