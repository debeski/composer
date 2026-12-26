"""Commands attached to the operator's terminal: a command inside a service and the service logs."""

import shlex
import sys
from typing import List, Optional

from ..constants import SUPERVISED_ONE_SHOT_PREFIX, SUPERVISOR_MODULE


class AttachedCommandsMixin:
    """Runs a command or the logs attached to the terminal."""

    def exec_in_service(
        self,
        service: str,
        command: List[str],
        manage: bool = False,
        shell: bool = False,
        fresh: bool = False,
    ) -> int:
        """Run a command inside a Compose service, attached to the terminal.

        Defaults to `docker compose exec` (the running container); `fresh` uses
        `docker compose run --rm` for a one-off container. `manage` prepends the
        Django entrypoint; `shell` wraps the command in `sh -c`. Returns the
        child exit code.
        """
        cmd = list(command)
        if manage:
            cmd = ["python", "manage.py"] + cmd
        if shell:
            cmd = ["sh", "-c", " ".join(cmd)]
        if manage:
            cmd = self.supervised_prefix(service, cmd) + cmd

        interactive = sys.stdin.isatty() and sys.stdout.isatty()
        action = ["run", "--rm"] if fresh else ["exec"]
        if not interactive:
            # Disable TTY allocation for piped/non-interactive use (CI, scripts).
            action.append("-T")
        action.append(service)

        argv = self.resolve_compose_cli() + self.build_compose_base_args() + action + cmd
        return self.run_command_interactive(argv, env=self.build_compose_env())

    def supervised_prefix(self, service: str, command: List[str]) -> List[str]:
        """The DjangoLux runtime supervisor prefix for a one-shot command, or [].

        A project ``manage.py`` generated before DjangoLux learned to resolve the
        runtime-active release imports the baked image package, so an exec'd
        ``collectstatic`` or doctor would run a different release than the one
        serving. When the service's own command runs under the supervisor, run
        the one-shot under it too (``--no-watch``, as the pre_start hooks do).
        """
        if any(SUPERVISOR_MODULE in token for token in command):
            return []
        config = self.compose_config_json() or {}
        services = config.get("services") if isinstance(config, dict) else None
        spec = services.get(service) if isinstance(services, dict) else None
        if not isinstance(spec, dict):
            return []
        tokens: List[str] = []
        for key in ("entrypoint", "command"):
            value = spec.get(key)
            if isinstance(value, str):
                try:
                    tokens += shlex.split(value)
                except ValueError:
                    continue
            elif isinstance(value, list):
                tokens += [str(item) for item in value]
        if any(SUPERVISOR_MODULE in token for token in tokens):
            return list(SUPERVISED_ONE_SHOT_PREFIX)
        return []

    def stream_service_logs(
        self,
        services: List[str],
        tail: str = "50",
        follow: bool = False,
        timestamps: bool = False,
        since: Optional[str] = None,
        until: Optional[str] = None,
        no_color: bool = False,
    ) -> int:
        """Attach `docker compose logs` to the terminal. Returns the exit code."""
        args = ["logs", "--tail", tail]
        if follow:
            args.append("--follow")
        if timestamps:
            args.append("--timestamps")
        if no_color or not sys.stdout.isatty():
            args.append("--no-color")
        if since:
            args.extend(["--since", since])
        if until:
            args.extend(["--until", until])
        args.extend(services)

        argv = self.resolve_compose_cli() + self.build_compose_base_args() + args
        return self.run_command_interactive(argv, env=self.build_compose_env())
