"""Which command a command line is. Commands that are not a deploy, restart or stop run from here and end the process; those three are only configured, and the pipeline runs them."""

import os
import sys
from typing import List, Optional

from ..cli import (
    parse_agent_args, parse_agent_check_args, parse_check_args, parse_enable_agent_args, parse_enable_executor_args,
    parse_executor_args, parse_watch_args,
)
from ..session import install_hangup_guard
from .command_line import _group_usage, _update_self_args, REMOVED_COMMANDS, stop_on_sigterm, TERMINAL_BOUND_COMMANDS


def _subcommand(group: str, commands: List[str], argv: List[str]) -> Optional[str]:
    """The command of ``group`` in ``argv``, or None once its usage was shown for want of one. An unknown one exits 2."""
    if len(argv) == 1 or argv[1] in {"-h", "--help"}:
        print(_group_usage(group, commands))
        return None
    if argv[1] not in commands:
        print(_group_usage(group, commands), file=sys.stderr)
        sys.exit(2)
    return argv[1]


class RoutingMixin:
    def _route(self, argv: List[str]) -> bool:
        """True when ``argv`` asks for a pipeline, which is now configured. False when its command has finished;
        most leave through ``sys.exit`` with their own code instead.

        The order matters: the hangup guard before anything can print or fail, the removed spellings before any
        command, and ``update ... self`` before ``update``.
        """
        if not argv or argv[0] not in TERMINAL_BOUND_COMMANDS:
            install_hangup_guard()
        self._refuse_removed_command(argv)
        command = argv[0] if argv else ""
        # Wrapper 7 resolves the pin with `update self --pin` from the
        # deployer it runs; an older wrapper passes a bare `update self`
        # and still gets the pull for its next run.
        if command == "self" or (command == "update" and "self" in argv[1:]):
            self._run_update_self(argv)
        elif command == "run":
            self.handle_run(argv[1:])
        elif command == "migrate":
            self.handle_migrate(argv[1:])
        elif command == "dlux":
            self._run_dlux_command(argv)
        elif command == "maintenance":
            self._run_maintenance_command(argv)
        elif command == "relay":
            self._run_relay_command(argv)
        elif command == "app-permissions":
            from ..app_permissions import run_cli

            sys.exit(run_cli(argv[1:]))
        elif command == "agent":
            return self._route_agent_command(argv)
        elif command == "executor":
            self._run_executor_command(argv)
        elif command in {"log", "logs"}:
            self.handle_log(argv[1:])
        elif command == "check":
            sys.exit(self.run_checkup(parse_check_args(argv[1:])))
        elif command == "pre-check":
            sys.exit(self.handle_pre_check(argv[1:]))
        else:
            return self._configure_pipeline(command, argv)
        return False

    @staticmethod
    def _refuse_removed_command(argv: List[str]) -> None:
        # What follows `run` is the command for the container, with its own options.
        if argv[:1] != ["run"] and any(
            token == "-uo" or token.startswith("--update-only")
            for token in argv
        ):
            print(
                "✖ -uo/--update-only has been replaced by 'composer pull'.",
                file=sys.stderr,
            )
            sys.exit(2)
        if argv and argv[0] in REMOVED_COMMANDS:
            print(
                f"✖ '{argv[0]}' was removed. Use 'composer {REMOVED_COMMANDS[argv[0]]}'.",
                file=sys.stderr,
            )
            sys.exit(2)

    def _run_update_self(self, argv: List[str]) -> None:
        """``update self``, and ``self update``, its old spelling."""
        if argv[0] == "self":
            if _subcommand("self", ["update"], argv) is None:
                return
            print("Note: 'self update' is deprecated; use 'composer update self'.", file=sys.stderr)
            self.handle_update_self(argv[2:])
            return
        self_args = _update_self_args(argv[1:])
        if self_args is None:
            print(
                "Usage: composer update self [--pin] [--allow-downgrade] "
                "[--allow-unverified-composer]  (updates only the deployer; "
                "takes no services or update options)",
                file=sys.stderr,
            )
            sys.exit(2)
        self.handle_update_self(self_args)

    @staticmethod
    def _run_dlux_command(argv: List[str]) -> None:
        action = _subcommand("dlux", ["check", "update", "rollback", "channel"], argv)
        if action is None:
            return
        from ..app_permissions import SHARED_UMASK
        from ..dlux_package_cli import (
            parse_dlux_channel_args, parse_dlux_update_args, run_dlux_channel, run_dlux_update,
        )

        # These write the runtime volume (here, or in the sibling they re-run
        # in): group-writable like every other Composer writer there.
        os.umask(SHARED_UMASK)
        if action == "channel":
            sys.exit(run_dlux_channel(parse_dlux_channel_args(argv[2:]), argv[2:]))
        sys.exit(run_dlux_update(parse_dlux_update_args(argv[2:], action=action), argv[2:]))

    @staticmethod
    def _run_maintenance_command(argv: List[str]) -> None:
        from ..maintenance_cli import COMMANDS, run_maintenance

        action = _subcommand("maintenance", COMMANDS, argv)
        if action is not None:
            sys.exit(run_maintenance(action, argv[2:]))

    @staticmethod
    def _run_relay_command(argv: List[str]) -> None:
        from ..relay_cli import COMMANDS, run_relay

        action = _subcommand("relay", COMMANDS, argv)
        if action is not None:
            sys.exit(run_relay(action, argv[2:]))

    def _route_agent_command(self, argv: List[str]) -> bool:
        """``agent ...``. True for the three that recreate, restart or stop the pair through the pipeline."""
        action = _subcommand("agent", ["check", "update", "restart", "off", "watch", "run", "enable"], argv)
        if action is None:
            return False
        if action == "check":
            from ..watcher import run_agent_check

            sys.exit(run_agent_check(parse_agent_check_args(argv[2:])))
        if action == "watch":
            from ..watcher import run_watch

            sys.exit(run_watch(parse_watch_args(argv[2:])))
        if action == "run":
            from ..agent import run_agent

            stopping = stop_on_sigterm()
            code = run_agent(parse_agent_args(argv[2:]))
            sys.exit(0 if stopping["signalled"] else code)
        if action == "enable":
            from ..agent_installer import run_enable_agent

            sys.exit(run_enable_agent(parse_enable_agent_args(argv[2:])))
        if action == "update":
            self.configure_agent_update(argv[2:])
        elif action == "restart":
            self.configure_agent_restart(argv[2:])
        else:
            self.configure_agent_off(argv[2:])
        return True

    @staticmethod
    def _run_executor_command(argv: List[str]) -> None:
        action = _subcommand("executor", ["run", "enable"], argv)
        if action == "run":
            from ..executor import run_executor

            stopping = stop_on_sigterm()
            code = run_executor(parse_executor_args(argv[2:]))
            sys.exit(0 if stopping["signalled"] else code)
        if action == "enable":
            from ..agent_installer import run_enable_executor

            sys.exit(run_enable_executor(parse_enable_executor_args(argv[2:])))

    def _configure_pipeline(self, command: str, argv: List[str]) -> bool:
        """A named pipeline command, or the plain start with only flags. False when it was ``--version``."""
        if command in {"restart", "-r", "--restart"}:
            self.configure_restart(argv[1:])
        elif command in {"stop", "down"}:
            self.configure_stop(argv[1:], command=command)
        elif command == "update":
            self.configure_update(argv[1:])
        elif command == "pull":
            self.configure_pull(argv[1:])
        else:
            return self.configure_start()
        return True
