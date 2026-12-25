"""Runs docker compose with this run's files and environment, falling back to the old docker-compose binary."""

import os
from typing import Dict, List, Optional, Tuple

from .. import registry_login
from ..constants import MIGRATOR_FLAGS_ENV


class ComposeCommandMixin:
    """Builds and runs Compose commands."""

    def build_compose_base_args(self) -> List[str]:
        base_args = []
        for file in self.active_compose_files:
            base_args.extend(["-f", file])

        if getattr(self, "_runtime_override_paused", False):
            return base_args
        self._refresh_stale_runtime_override()
        if self.compose_runtime_override and self.compose_runtime_override.exists():
            base_args.extend(["-f", str(self.compose_runtime_override)])
        return base_args

    def build_compose_env(self) -> Dict[str, str]:
        env = os.environ.copy()
        if self.dev_mode and not self.compose_file:
            env["NGINX_PORT"] = "81"
        if self.dev_mode:
            # Dev mode forces debug on, overriding any DEBUG value the
            # environment/compose may carry (covers ${DEBUG} interpolation).
            env["DEBUG"] = "True"
            env["DEBUG_STATUS"] = "True"
        env["COMPOSER_VERSION"] = self.composer_version
        # The generated project runs the migrator as a native Compose `pre_start`
        # step, which is static in the compose file. Compose interpolates this
        # variable into it, so a deploy's -mm / -nm / -a still reach it. Always
        # set, never left to leak in from the ambient environment: an empty value
        # is the correct default and a stale export must not become a flag.
        env[MIGRATOR_FLAGS_ENV] = " ".join(self.migrator_flags())
        env.setdefault("BUILDKIT_PROGRESS", "plain")
        # A private WEB_IMAGE registry: pulls (and an `up` that has to fetch an
        # image) need the login, and the daemon takes it from this client only.
        login = registry_login.docker_config(env)
        if login:
            env["DOCKER_CONFIG"] = login
        return env

    def get_compose_commands(self, args: List[str]) -> List[List[str]]:
        base_args = self.build_compose_base_args()
        return [
            ["docker", "compose"] + base_args + args,
            ["docker-compose"] + base_args + args,
        ]

    def resolve_compose_cli(self) -> List[str]:
        """Pick the working Compose CLI once.

        Interactive exec/run inherit the terminal and can't inspect captured
        output, so the usual streaming fallback doesn't apply. Probe the plugin
        form quietly and fall back to the legacy `docker-compose` binary.
        """
        ok, out, err = self.run_command(["docker", "compose", "version"], timeout=10)
        if ok:
            return ["docker", "compose"]
        if self.should_fallback_to_docker_compose(out, err):
            return ["docker-compose"]
        return ["docker", "compose"]

    def should_fallback_to_docker_compose(self, stdout: str, stderr: str) -> bool:
        combined = f"{stdout}\n{stderr}".lower()
        if "is not a docker command" in combined:
            return True
        return (
            "no such file or directory" in combined
            and ("'docker'" in combined or '"docker"' in combined or "docker.exe" in combined)
        )

    def run_docker_compose(
        self,
        args: List[str],
        timeout: Optional[float] = None,
    ) -> Tuple[bool, str, str]:
        env = self.build_compose_env()
        commands = self.get_compose_commands(args)

        success, out, err = self.run_command(commands[0], timeout=timeout, env=env)
        if success or not self.should_fallback_to_docker_compose(out, err):
            return success, out, err
        return self.run_command(commands[1], timeout=timeout, env=env)

    def run_docker_compose_streaming(
        self,
        args: List[str],
        timeout: Optional[float] = None,
        progress_callback=None,
    ) -> Tuple[bool, str, str]:
        env = self.build_compose_env()
        commands = self.get_compose_commands(args)

        success, out, err = self.run_command_streaming(
            commands[0],
            timeout=timeout,
            env=env,
            progress_callback=progress_callback,
        )
        if success or not self.should_fallback_to_docker_compose(out, err):
            return success, out, err
        return self.run_command_streaming(
            commands[1],
            timeout=timeout,
            env=env,
            progress_callback=progress_callback,
        )
