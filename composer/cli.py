import argparse
import sys


def _add_post_check_options(parser):
    """The opt-in ``check`` once the deploy is healthy (``COMPOSER_POST_CHECK``)."""
    post_check = parser.add_mutually_exclusive_group()
    post_check.add_argument(
        "--post-check",
        dest="post_check",
        action="store_const",
        const="report",
        help=(
            "Once the deploy is healthy, run 'check' and change nothing: a FAIL makes this "
            "run exit 3, WARNs are printed (overrides COMPOSER_POST_CHECK)"
        ),
    )
    post_check.add_argument(
        "--post-check-fix",
        dest="post_check",
        action="store_const",
        const="fix",
        help=(
            "Once the deploy is healthy, run 'check --fix -y': it can rewrite stack files and "
            "recreate services; a FAIL left after it makes this run exit 3"
        ),
    )
    post_check.add_argument(
        "--no-post-check",
        dest="post_check",
        action="store_const",
        const="off",
        help="Do not run the post-deploy check, whatever COMPOSER_POST_CHECK says",
    )


def _add_pre_check_option(parser):
    parser.add_argument(
        "--no-pre-check",
        dest="no_pre_check",
        action="store_true",
        help="Start without the check that comes before every start (COMPOSER_PRE_CHECK=on|report|off)",
    )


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


def parse_update_args(argv):
    """Parse arguments for the `update` subcommand (composer update ...)."""
    parser = argparse.ArgumentParser(
        prog="composer update",
        description=(
            "Update the Composer deployer first (through wrapper 5 or newer), "
            "then pull the latest image(s), recreate the affected containers, "
            "wait for health checks, and run post-start tasks. Name services to "
            "scope both the pull and the recreate; the deployer is then left as is. "
            "'composer update self' updates only the deployer."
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
        "-b",
        "--build",
        action="store_true",
        help="Force build of images before recreating containers (--build)",
    )
    parser.add_argument(
        "--force",
        action="store_true",
        help="Deploy an older image anyway: bypass the version gate and the downgrade guard",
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
        "--status-file",
        metavar="PATH",
        help="Write a JSON deploy-status file to PATH (overrides COMPOSER_STATUS_FILE)",
    )
    _add_post_check_options(parser)
    _add_pre_check_option(parser)
    parser.add_argument(
        "service",
        nargs="*",
        help="Update only these Compose services (default: every service)",
    )
    return parser.parse_args(argv)


def parse_pull_args(argv):
    parser = argparse.ArgumentParser(
        prog="composer pull",
        description=(
            "Pull the latest image(s) without recreating containers, running "
            "health checks, or executing post-start tasks."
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
        help="Write a JSON pull-status file to PATH (overrides COMPOSER_STATUS_FILE)",
    )
    parser.add_argument(
        "service",
        nargs="*",
        help="Pull only these Compose services (default: every service)",
    )
    return parser.parse_args(argv)


def _add_pin_options(parser):
    parser.add_argument(
        "--allow-unverified-composer",
        action="store_true",
        help=(
            "When GitHub or Sigstore cannot be reached, pin the registry's digest for the "
            "release's own tag instead of refusing (never overrides a signature that fails)"
        ),
    )


def _update_self_parser():
    parser = argparse.ArgumentParser(
        prog="composer update self",
        description=(
            "Pin the Composer deployer to the channel's newest signed release "
            "(.composer-image), then pull it."
        ),
    )
    parser.add_argument(
        "--pin",
        action="store_true",
        help="Resolve, verify and write the pin only; the wrapper pulls it",
    )
    parser.add_argument(
        "--allow-downgrade",
        action="store_true",
        help="Accept a release older than the current pin",
    )
    _add_pin_options(parser)
    return parser


def update_self_options():
    """Every option string `update self` accepts (wrapper 7 passes ``--pin``)."""
    return frozenset(
        option for action in _update_self_parser()._actions for option in action.option_strings
    )


def parse_update_self_args(argv):
    return _update_self_parser().parse_args(argv)


def parse_check_args(argv):
    """Parse arguments for the `check` subcommand (composer check ...)."""
    parser = argparse.ArgumentParser(
        prog="composer check",
        description=(
            "Diagnose the outside of a DLUX stack: Docker, Compose config, "
            "secrets, required environment variables, topology, and version "
            "drift. Deep, app-level checks are relayed to the container."
        ),
    )
    parser.add_argument(
        "--files",
        nargs="?",
        const=".",
        metavar="FOLDER",
        help=(
            "Judge the stack files in FOLDER (default: this one) by their text alone: no Docker, no secrets, "
            "no running stack. For a pipeline's merge request"
        ),
    )
    parser.add_argument(
        "--dlux",
        metavar="VERSION",
        default="",
        help="With --files: the DjangoLux the project uses (default: read from its requirements)",
    )
    parser.add_argument("-f", "--file", help="Specify an alternate compose file")
    parser.add_argument(
        "-d",
        "--dev",
        action="store_true",
        help="Target the dev compose files (adds compose.dev.yml override)",
    )
    parser.add_argument(
        "--fix",
        action="store_true",
        help=(
            "Apply guarded safe fixes (remove obsolete pgadmin/db-backup services "
            "and their legacy proxy routes, and migrate a legacy "
            "composer-updater topology), then stop and remove the services they "
            "drop and recreate the running services they change"
        ),
    )
    parser.add_argument(
        "-y",
        "--yes",
        action="store_true",
        help="Confirm --fix actions up front instead of being prompted",
    )
    parser.add_argument(
        "--no-recreate",
        action="store_true",
        help=(
            "With --fix, change the files only: running services keep their definition until "
            "'./start.sh' recreates them (dropped services are still removed)"
        ),
    )
    # An Operations panel apply runs inside the resident pair (the executor
    # starts it with this flag): it must not recreate the pair under itself.
    parser.add_argument("--resident-apply", action="store_true", help=argparse.SUPPRESS)
    parser.add_argument(
        "--deep",
        action="store_true",
        help="Also relay the in-container doctor (app-level checks)",
    )
    parser.add_argument(
        "--deep-service",
        default="web",
        metavar="SERVICE",
        help="Service to run the in-container doctor in (default: web)",
    )
    parser.add_argument(
        "--deep-command",
        default="python manage.py dlux_doctor",
        metavar="CMD",
        help="In-container doctor command (default: 'python manage.py dlux_doctor')",
    )
    channel = parser.add_mutually_exclusive_group()
    channel.add_argument(
        "--beta",
        action="store_true",
        help=(
            "Switch this project to the beta Composer channel: the wrapper and "
            "the resident agent/executor pair move to debeski/composer:beta"
        ),
    )
    channel.add_argument(
        "--stable",
        action="store_true",
        help="Return this project to the stable Composer channel (debeski/composer:latest)",
    )
    _add_pin_options(parser)
    parser.add_argument("--json", action="store_true", help="Emit results as JSON")
    return parser.parse_args(argv)


def parse_agent_check_args(argv):
    parser = argparse.ArgumentParser(
        prog="composer agent check",
        description=(
            "Check whether newer image tag digests are available without pulling "
            "or restarting services. Deployment checks publish availability for "
            "the UI unless --no-publish is set."
        ),
    )
    parser.add_argument(
        "--json",
        action="store_true",
        help="Print the complete machine-readable availability document",
    )
    parser.add_argument(
        "--availability-file",
        metavar="PATH",
        help="Write to PATH instead of publishing through the deployment agent",
    )
    parser.add_argument(
        "--no-publish", action="store_true",
        help="Only report availability; do not refresh the deployment UI",
    )
    parser.add_argument("-f", "--file", help="Specify an alternate compose file")
    parser.add_argument("-d", "--dev", action="store_true", help="Use compose.dev.yml")
    parser.add_argument(
        "image",
        nargs="*",
        metavar="IMAGE",
        help=(
            "Tagged image reference to check; repeat for multiple images "
            "(diagnostic only when explicit; default: deployment publisher's "
            "watched images, then COMPOSER_CHECK_IMAGE, WEB_IMAGE, or Compose discovery)"
        ),
    )
    return parser.parse_args(argv)


def _parse_agent_service_args(argv, prog, description, *, status_file=False, pin=False):
    parser = argparse.ArgumentParser(prog=prog, description=description)
    if pin:
        parser.add_argument(
            "--allow-downgrade",
            action="store_true",
            help="Accept a release older than the current pin",
        )
        _add_pin_options(parser)
    parser.add_argument("-f", "--file", help="Specify an alternate compose file")
    parser.add_argument(
        "-d",
        "--dev",
        action="store_true",
        help="Target the dev compose files (adds compose.dev.yml override)",
    )
    if status_file:
        parser.add_argument(
            "--status-file",
            metavar="PATH",
            help="Write operation status JSON to PATH",
        )
    return parser.parse_args(argv)


def parse_agent_update_args(argv):
    return _parse_agent_service_args(
        argv,
        "composer agent update",
        "Pin the channel's newest signed Composer release, then pull and recreate "
        "only this stack's resident pair (composer-agent, plus composer-executor "
        "when defined).",
        status_file=True,
        pin=True,
    )


def parse_agent_restart_args(argv):
    return _parse_agent_service_args(
        argv,
        "composer agent restart",
        "Restart and health-check only this stack's resident pair (composer-agent, "
        "plus composer-executor when defined).",
        status_file=True,
    )


def parse_agent_off_args(argv):
    return _parse_agent_service_args(
        argv,
        "composer agent off",
        "Stop this stack's resident pair (composer-agent, plus composer-executor when "
        "defined) without changing the application.",
    )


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


def parse_watch_args(argv):
    """Parse arguments for the `agent watch` subcommand."""
    parser = argparse.ArgumentParser(
        prog="composer agent watch",
        description=(
            "Resident updater. Watches a trigger file and, on each new request "
            "(a changed token / mtime), runs a full update via 'composer update' "
            "(pull + version gate + recreate + health + post_start). Records the "
            "processed token in <trigger-file>.ack so a request survives restarts "
            "and is not re-run."
        ),
    )
    parser.add_argument(
        "--trigger-file",
        required=True,
        metavar="PATH",
        help="File watched for update requests (JSON with a 'token', or any file — mtime is the token)",
    )
    parser.add_argument(
        "--interval",
        type=float,
        default=15.0,
        metavar="SECONDS",
        help="Seconds between trigger checks (default: 15, min 2)",
    )
    parser.add_argument(
        "--status-file",
        metavar="PATH",
        help="Deploy-status file for each update run (exported as COMPOSER_STATUS_FILE to the child)",
    )
    parser.add_argument(
        "--log-file",
        metavar="PATH",
        help="Console log file for each update run (default: 'deploy-log.txt' beside --status-file); exported as COMPOSER_LOG_FILE",
    )
    parser.add_argument("-f", "--file", help="Alternate compose file (passed through to each update)")
    parser.add_argument(
        "-d",
        "--dev",
        action="store_true",
        help="Use the dev compose files for each update (adds compose.dev.yml)",
    )
    parser.add_argument(
        "--check-image",
        action="append",
        metavar="IMAGE",
        help="Image ref to poll the registry for a newer digest (repeatable); enables the availability check",
    )
    parser.add_argument(
        "--check-interval",
        type=float,
        default=900.0,
        metavar="SECONDS",
        help="Seconds between registry and PyPI checks (default: 900, min 60); DjangoLux 1.9.0+ overrides it from Options",
    )
    parser.add_argument(
        "--availability-file",
        metavar="PATH",
        help="Write image-update availability JSON to PATH (requires --check-image)",
    )
    parser.add_argument(
        "--once",
        action="store_true",
        help="Process at most one pending request, then exit (for testing)",
    )
    parser.add_argument(
        "--package-trigger-file",
        default=None,
        help=(
            "Local DLUX inline package-update trigger "
            "(default: 'package-update-request.json' beside the image trigger)"
        ),
    )
    return parser.parse_args(argv)


def parse_agent_args(argv):
    parser = argparse.ArgumentParser(
        prog="composer agent run",
        description=(
            "Resident deployment agent. Preserves the local DLUX trigger/status "
            "contract and optionally connects outbound to a DLUX control plane."
        ),
    )
    parser.add_argument(
        "--control-url",
        default=None,
        help="Control-plane base URL (default: COMPOSER_CONTROL_URL)",
    )
    parser.add_argument(
        "--enrollment-token",
        default=None,
        help="One-use enrollment token (default: COMPOSER_ENROLLMENT_TOKEN)",
    )
    parser.add_argument(
        "--state-dir",
        default=None,
        help="Private durable agent state directory (default: COMPOSER_AGENT_STATE_DIR or /var/lib/composer-agent)",
    )
    parser.add_argument(
        "--bridge-dir",
        default=None,
        help="DLUX typed bridge directory (default: sibling 'agent' directory beside the trigger file)",
    )
    parser.add_argument(
        "--trigger-file",
        default="/opt/dlux-runtime/state/image-update-request.json",
        help="Local DLUX image-update trigger file",
    )
    parser.add_argument("--status-file", help="Local deploy-status JSON file")
    parser.add_argument("--log-file", help="Local sanitized deploy log file")
    parser.add_argument("--interval", type=float, default=2.0, help="Local work-loop interval")
    parser.add_argument("-f", "--file", help="Alternate compose file")
    parser.add_argument("-d", "--dev", action="store_true", help="Use compose.dev.yml")
    parser.add_argument("--check-image", action="append", metavar="IMAGE")
    parser.add_argument("--check-interval", type=float, default=900.0)
    parser.add_argument("--availability-file")
    parser.add_argument(
        "--allow-http-localhost",
        action="store_true",
        help="Allow an http://localhost control URL for development only",
    )
    parser.add_argument("--once", action="store_true", help="Run one local agent iteration")
    return parser.parse_args(argv)


def parse_enable_agent_args(argv):
    parser = argparse.ArgumentParser(
        prog="composer agent enable",
        description=(
            "Replace a recognized generated DLUX composer-updater block with the "
            "hardened composer-agent topology. The default is a read-only dry run."
        ),
    )
    parser.add_argument("--apply", action="store_true", help="Apply after Compose validation")
    parser.add_argument(
        "--project-dir",
        default=".",
        help="Generated DLUX project directory (default: current directory)",
    )
    parser.add_argument("-f", "--file", help="Compose file relative to the project directory")
    parser.add_argument(
        "--allow-unverified-dlux",
        action="store_true",
        help="Allow apply when a DjangoLux 1.5+ dependency cannot be verified",
    )
    parser.add_argument("--json", action="store_true", help=argparse.SUPPRESS)
    return parser.parse_args(argv)


def parse_enable_executor_args(argv):
    parser = argparse.ArgumentParser(
        prog="composer executor enable",
        description=(
            "Harden a generated composer-agent stack: move Docker write authority "
            "into a composer-executor, demote docker-socket-proxy to read-only, and "
            "keep the agent read-only. The default is a read-only dry run."
        ),
    )
    parser.add_argument("--apply", action="store_true", help="Apply after Compose validation")
    parser.add_argument(
        "--project-dir",
        default=".",
        help="Generated DLUX project directory (default: current directory)",
    )
    parser.add_argument("-f", "--file", help="Compose file relative to the project directory")
    parser.add_argument(
        "--allow-unverified-dlux",
        action="store_true",
        help="Allow apply when a DjangoLux 1.5+ dependency cannot be verified",
    )
    parser.add_argument("--json", action="store_true", help=argparse.SUPPRESS)
    return parser.parse_args(argv)


def parse_executor_args(argv):
    parser = argparse.ArgumentParser(
        prog="composer executor run",
        description=(
            "Run the privileged composer-executor: the sole holder of Docker "
            "authority. Serves a private Unix socket for the agent's typed "
            "restart/recovery operations. Not for interactive use."
        ),
    )
    parser.add_argument(
        "--socket",
        metavar="PATH",
        help="Unix socket path (default: COMPOSER_EXECUTOR_SOCKET or the runtime default)",
    )
    parser.add_argument(
        "--trigger-file",
        metavar="PATH",
        help="Image-update trigger file to watch and perform (enables the watch loop)",
    )
    parser.add_argument("--status-file", metavar="PATH", help="Deploy status JSON path")
    parser.add_argument("--interval", type=float, default=2.0, help="Watch poll interval seconds")
    parser.add_argument("-f", "--file", help="Alternate compose file")
    parser.add_argument("-d", "--dev", action="store_true", help="Target the dev compose files")
    return parser.parse_args(argv)
