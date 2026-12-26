"""The plain start (composer with only flags, and its --help text) and pre-check."""

import argparse
import sys

from .shared_options import _add_post_check_options, _add_pre_check_option

#: Not argparse's 2, which says that a start would be refused.
EXIT_USAGE = 64


def parse_pre_check_args(argv):
    """Parse arguments for the `pre-check` subcommand."""
    parser = argparse.ArgumentParser(
        prog="composer pre-check",
        description=(
            "Say what the next start would repair first, warn about or refuse, and change nothing. "
            "Exit 2 when a start would be refused, 64 on a wrong option: for a pipeline's step before the start."
        ),
    )
    parser.add_argument("-f", "--file", help="Specify an alternate compose file")
    parser.add_argument("-d", "--dev", action="store_true", help="A development start, which is not checked")

    def error(message):
        parser.print_usage(sys.stderr)
        parser.exit(EXIT_USAGE, f"{parser.prog}: error: {message}\n")

    parser.error = error
    return parser.parse_args(argv)


def parse_args():
    """Parse command line arguments."""
    parser = argparse.ArgumentParser(
        description="Launch Docker Compose environments with secrets",
        epilog=(
            "subcommands:\n"
            "  run [-m] [-s] [-F] <service> <command...>\n"
            "      Run a command inside a service (docker compose exec).\n"
            "      -m/--manage prepends 'python manage.py'; -s/--shell runs via 'sh -c';\n"
            "      -F/--fresh starts a one-off container (docker compose run --rm).\n"
            "      Run 'composer run --help' for details.\n"
            "  migrate [-s SERVICE] [-f FILE] [-d] [MIGRATOR_ARGS...]\n"
            "      Run the DLUX migrator in web (or --service SERVICE), forwarding\n"
            "      every remaining argument. Run 'composer migrate --help'.\n"
            "  restart [-f FILE] [-d] [--status-file PATH] [service]\n"
            "      Restart running containers (short alias: composer -r).\n"
            "      Run 'composer restart --help' for details.\n"
            "  update [-b] [--force] [--post-check|--post-check-fix] [-f FILE] [-d] [service...]\n"
            "      Update the Composer deployer first (wrapper 5+), then pull the\n"
            "      latest image(s), recreate, health-check, and run post-start tasks.\n"
            "      Name services to update only those; the deployer is left as is.\n"
            "      --post-check runs 'check' once the deploy is healthy (exit 3 on a\n"
            "      FAIL); --post-check-fix runs 'check --fix -y' (COMPOSER_POST_CHECK).\n"
            "  pre-check [-f FILE] [-d]\n"
            "      Say what the next start would repair, warn about or refuse, and\n"
            "      change nothing (exit 2 when it would be refused).\n"
            "  pull [-f FILE] [-d] [service...]\n"
            "      Pull images without recreating containers.\n"
            "  update self\n"
            "      Update only the Composer deployer image, not the stack.\n"
            "  self update\n"
            "      Deprecated alias of 'update self'.\n"
            "  stop [-v] [-p] [-y] [-f FILE] [-d] [service...]\n"
            "      Stop and remove containers, or only the named services.\n"
            "      -v/--volumes and -p/--purge are destructive and ask for\n"
            "      confirmation unless -y/--yes is given (alias: composer down).\n"
            "      Run 'composer stop --help' for details.\n"
            "  check [--fix] [-y] [--no-recreate] [--deep] [--json] [--beta|--stable] [-f FILE] [-d]\n"
            "      Doctor: verify Docker, compose config, secrets, required env,\n"
            "      topology, and version drift; --fix applies safe migrations and\n"
            "      recreates what they change, --deep relays the in-container checks.\n"
            "      Run 'composer check --help'.\n"
            "  agent check [--json] [--availability-file PATH] [IMAGE ...]\n"
            "      Compare remote tag digests with locally pulled images without\n"
            "      pulling or deploying. Defaults to COMPOSER_CHECK_IMAGE,\n"
            "      WEB_IMAGE, or the compose file's agent-watched images.\n"
            "  agent update | agent restart | agent off\n"
            "      Update, restart, or stop this stack's resident pair: composer-agent,\n"
            "      plus composer-executor when the stack defines it.\n"
            "  log [-n N|all] [--follow] [-f FILE] [-d] [service...]\n"
            "      Read Compose logs for the whole stack or named services\n"
            "      (default: last 50 lines). Run 'composer log --help'.\n"
            "  agent watch --trigger-file PATH [--interval N]\n"
            "      Resident updater: watch a trigger file and run a full update\n"
            "      (pull + version gate + recreate + health + post_start) on each\n"
            "      new request. Run 'composer agent watch --help' for details.\n"
            "  agent run [--control-url URL] [--state-dir PATH]\n"
            "      Durable resident deployment agent with local DLUX handoff and\n"
            "      outbound control-plane connectivity. Run 'composer agent run --help'.\n"
            "  agent enable [--apply]\n"
            "      Migrate a generated DLUX project from composer-updater to\n"
            "      composer-agent. Dry-run by default.\n"
            "  executor run | executor enable\n"
            "      Run the privileged executor, or harden an agent stack into the\n"
            "      executor topology. Run 'composer executor --help'.\n"
            "  dlux check | dlux update | dlux rollback | dlux channel\n"
            "      Check, apply, or roll back inline DjangoLux package releases.\n"
            "      Run 'composer dlux --help'.\n"
            "  app-permissions revert MANIFEST\n"
            "      Undo a group-access grant on app data ('check --fix' grants it).\n"
            "  relay list | relay approve\n"
            "      Review the outbound operations a project declares in relay/operations.json,\n"
            "      and approve them (pins their digests in relay/operations.lock).\n"
            "      Run 'composer relay --help'."
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument("-f", "--file", help="Specify an alternate compose file")
    parser.add_argument(
        "-d",
        "--dev",
        action="store_true",
        help="Development mode: also load the compose.dev.yml override (two compose files)",
    )
    parser.add_argument(
        "--skip-config", action="store_true",
        help="Skip automatic config.json import and leave initial setup available (DjangoLux 1.9.4+)",
    )
    migrations = parser.add_mutually_exclusive_group()
    migrations.add_argument(
        "-nm",
        "--no-migrate",
        action="store_true",
        help="Skip makemigrations and migrate; static files are still collected",
    )
    migrations.add_argument(
        "-mm",
        "--make-migrations",
        action="store_true",
        help="Force makemigrations for every app, then migrate (mutually exclusive with -nm)",
    )
    parser.add_argument(
        "-a",
        "--app",
        help="Target app for initialization (passed to migrator)",
    )
    parser.add_argument(
        "-u",
        dest="update",
        nargs="?",
        const=True,
        metavar="SERVICE",
        help="Pull latest image(s) then recreate immediately; pass a service name to update and recreate only that service",
    )
    parser.add_argument(
        "-b",
        "--build",
        action="store_true",
        help="Force build of images before starting containers (--build)",
    )
    parser.add_argument(
        "--force",
        action="store_true",
        help="Deploy an older image anyway: bypass the version gate and the downgrade guard",
    )
    parser.add_argument(
        "--status-file",
        metavar="PATH",
        help="Write a JSON deploy-status file to PATH (overrides COMPOSER_STATUS_FILE)",
    )
    _add_post_check_options(parser)
    _add_pre_check_option(parser)
    parser.add_argument(
        "--down",
        action="store_true",
        help="Run docker compose down instead of up",
    )
    parser.add_argument(
        "-v",
        "--volumes",
        action="store_true",
        help="Remove volumes when using --down",
    )
    parser.add_argument(
        "-p",
        "--purge",
        action="store_true",
        help="Purge with --down: remove built untagged images, volumes, networks, orphans, and dangling build cache",
    )
    parser.add_argument(
        "-y",
        "--yes",
        action="store_true",
        help="Answer 'yes' to confirmation prompts for destructive actions (-v, -p)",
    )
    parser.add_argument(
        "--version",
        action="store_true",
        help="Print Composer version and exit",
    )

    return parser.parse_args()
