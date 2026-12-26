"""The options of check."""

import argparse

from .shared_options import _add_pin_options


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
