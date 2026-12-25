"""The one-shot agent commands an operator types: agent check, update, restart, off and enable, and executor enable."""

import argparse

from .shared_options import _add_pin_options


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
