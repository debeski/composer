"""update, pull and update self."""

import argparse

from .shared_options import _add_pin_options, _add_post_check_options, _add_pre_check_option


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
