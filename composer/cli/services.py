"""The commands on running services: stop (and its old name down), log, run, migrate and restart."""

import argparse


def parse_stop_args(argv, prog="composer stop"):
    """Parse arguments for the `stop` subcommand (composer stop ...)."""
    parser = argparse.ArgumentParser(
        prog=prog,
        description=(
            "Stop and remove this project's containers, or only the named "
            "services. Secrets, health checks, and post-start tasks are skipped. "
            "Destructive options (-v, -p) require an explicit confirmation."
        ),
    )
    parser.add_argument("-f", "--file", help="Specify an alternate compose file")
    parser.add_argument(
        "-d",
        "--dev",
        action="store_true",
        help="Target the dev compose files (adds compose.dev.yml override)",
    )
    parser.add_argument(
        "-v",
        "--volumes",
        action="store_true",
        help="Also remove named volumes (destructive: stored data is lost)",
    )
    parser.add_argument(
        "-p",
        "--purge",
        action="store_true",
        help="Also remove volumes, built untagged images, orphans, and dangling build cache",
    )
    parser.add_argument(
        "-y",
        "--yes",
        action="store_true",
        help="Confirm the destructive options up front instead of being prompted",
    )
    parser.add_argument(
        "service",
        nargs="*",
        help="Stop only these Compose services (default: the whole project)",
    )
    return parser.parse_args(argv)


def parse_down_args(argv):
    """Deprecated alias kept for `composer down ...`."""
    return parse_stop_args(argv, prog="composer down")


def parse_log_args(argv):
    """Parse arguments for the `log` subcommand (composer log ...)."""
    parser = argparse.ArgumentParser(
        prog="composer log",
        description=(
            "Read Compose logs for the whole stack or for named services. "
            "Shows the last 50 lines per service by default."
        ),
    )
    parser.add_argument("-f", "--file", help="Specify an alternate compose file")
    parser.add_argument(
        "-d",
        "--dev",
        action="store_true",
        help="Target the dev compose files (adds compose.dev.yml override)",
    )
    parser.add_argument(
        "-n",
        "--tail",
        default="50",
        metavar="N",
        help="Lines to show per service; 'all' or 0 shows the full log (default: 50)",
    )
    parser.add_argument(
        "-F",
        "--follow",
        action="store_true",
        help="Stream new log output until interrupted",
    )
    parser.add_argument(
        "-t",
        "--timestamps",
        action="store_true",
        help="Prefix each line with its timestamp",
    )
    parser.add_argument(
        "--since",
        metavar="TIME",
        help="Only show logs after this point (e.g. 10m, 2h, 2026-07-24T10:00:00)",
    )
    parser.add_argument(
        "--until",
        metavar="TIME",
        help="Only show logs before this point",
    )
    parser.add_argument(
        "--no-color",
        action="store_true",
        help="Disable the per-service color prefix",
    )
    parser.add_argument(
        "service",
        nargs="*",
        help="Read only these Compose services (default: every service)",
    )
    return parser.parse_args(argv)


def parse_run_args(argv):
    """Parse arguments for the `run` subcommand (composer run ...)."""
    parser = argparse.ArgumentParser(
        prog="composer run",
        description="Run a command inside a Compose service (docker compose exec/run).",
    )
    parser.add_argument(
        "-m",
        "--manage",
        action="store_true",
        help="Run as a Django management command (prepends 'python manage.py')",
    )
    parser.add_argument(
        "-s",
        "--shell",
        action="store_true",
        help="Run the command through a shell (sh -c) so pipes/&&/redirection work",
    )
    parser.add_argument(
        "-F",
        "--fresh",
        action="store_true",
        help="Start a one-off container (docker compose run --rm) instead of exec into the running one",
    )
    parser.add_argument("-f", "--file", help="Specify an alternate compose file")
    parser.add_argument(
        "-d",
        "--dev",
        action="store_true",
        help="Target the dev compose files (adds compose.dev.yml override)",
    )
    parser.add_argument("service", help="Compose service name")
    parser.add_argument(
        "command",
        nargs=argparse.REMAINDER,
        help="Command (and its arguments) to run inside the service",
    )
    return parser.parse_args(argv)


def parse_migrate_args(argv):
    """Parse Composer's options and leave all other options for migrator."""
    parser = argparse.ArgumentParser(
        prog="composer migrate",
        description=(
            "Run the DLUX migrator in a running Compose service. Composer uses "
            "the service's org.dlux.post-start command when declared, otherwise "
            "the existing dlux-updater supervisor (with the packaged supervisor "
            "as the default). Unrecognized arguments are "
            "forwarded unchanged to 'python manage.py migrator'."
        ),
    )
    parser.add_argument(
        "-s",
        "--service",
        default="web",
        help="Compose service in which to run migrator (default: web)",
    )
    parser.add_argument("-f", "--file", help="Specify an alternate compose file")
    parser.add_argument(
        "-d",
        "--dev",
        action="store_true",
        help="Target the dev compose files (adds compose.dev.yml override)",
    )
    args, migrator_args = parser.parse_known_args(argv)
    if migrator_args[:1] == ["--"]:
        migrator_args = migrator_args[1:]
    args.migrator_args = migrator_args
    return args


def parse_restart_args(argv):
    """Parse arguments for the `restart` subcommand (composer restart ...)."""
    parser = argparse.ArgumentParser(
        prog="composer restart",
        description=(
            "Restart running Compose containers, then wait for their health checks. "
            "Containers are preserved and post-start tasks are not run."
        ),
    )
    parser.add_argument("-f", "--file", help="Specify an alternate compose file")
    parser.add_argument(
        "-d",
        "--dev",
        action="store_true",
        help="Target the dev compose files (adds compose.dev.yml override)",
    )
    parser.add_argument(
        "--status-file",
        metavar="PATH",
        help="Write a JSON restart-status file to PATH (overrides COMPOSER_STATUS_FILE)",
    )
    parser.add_argument(
        "service",
        nargs="*",
        help="Restart only these Compose services, as Docker Compose does (default: all services)",
    )
    return parser.parse_args(argv)
