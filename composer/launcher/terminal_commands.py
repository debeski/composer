"""The commands that are the terminal they were typed in: run, migrate and log. Each ends the process with the command's own exit code."""

import sys

from ..cli import parse_log_args, parse_migrate_args, parse_run_args


class TerminalCommandsMixin:
    """composer run, migrate and log."""

    def handle_run(self, argv):
        """`composer run [opts] <service> <command...>` — exec into a service."""
        run_args = parse_run_args(argv)
        if not run_args.command:
            print(
                "✖ run: no command given.\n"
                "  Usage: composer run [-m] [-s] [-F] <service> <command...>",
                file=sys.stderr,
            )
            sys.exit(2)

        self.compose_file = run_args.file
        self.dev_mode = run_args.dev
        self.resolve_active_compose_files()

        code = self.exec_in_service(
            run_args.service,
            run_args.command,
            manage=run_args.manage,
            shell=run_args.shell,
            fresh=run_args.fresh,
        )
        sys.exit(code)

    def handle_migrate(self, argv):
        """`composer migrate`: run DLUX's migrator with visible, attached output."""
        args = parse_migrate_args(argv)
        self.compose_file = args.file
        self.dev_mode = args.dev
        self.resolve_active_compose_files()

        command = self.migrator_command_for_service(args.service)
        code = self.exec_in_service(args.service, command + args.migrator_args)
        sys.exit(code)

    def handle_log(self, argv):
        """`composer log [opts] [service...]` — read Compose service logs."""
        log_args = parse_log_args(argv)
        tail = str(log_args.tail).strip().lower()
        if tail in {"0", "-1", "all"}:
            tail = "all"
        elif not tail.isdigit():
            print(
                f"✖ log: --tail expects a line count or 'all', got {log_args.tail!r}.",
                file=sys.stderr,
            )
            sys.exit(2)

        self.compose_file = log_args.file
        self.dev_mode = log_args.dev
        self.resolve_active_compose_files()

        code = self.stream_service_logs(
            log_args.service,
            tail=tail,
            follow=log_args.follow,
            timestamps=log_args.timestamps,
            since=log_args.since,
            until=log_args.until,
            no_color=log_args.no_color,
        )
        sys.exit(code)
