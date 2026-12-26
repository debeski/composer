"""The command line of `dlux check`, `dlux update` and `dlux rollback`."""

from __future__ import annotations

import argparse
import os

DEFAULT_RUNTIME_ROOT = "/opt/dlux-runtime"


def parse_dlux_update_args(argv, *, action="update"):
    if action not in {"check", "update", "rollback"}:
        raise ValueError(f"unsupported dlux action: {action}")
    parser = argparse.ArgumentParser(
        prog=f"composer dlux {action}",
        description="Check, apply, or roll back an inline DjangoLux release on the runtime volume.",
    )
    parser.add_argument(
        "--version", default="",
        help=("Target version (default: the newest eligible release; for rollback, the newest "
              "staged release below the active one)"),
    )
    parser.add_argument(
        "--runtime-root",
        default=os.environ.get("DLUX_UPDATE_RUNTIME_ROOT", DEFAULT_RUNTIME_ROOT),
        help="DjangoLux runtime volume root",
    )
    parser.add_argument("-f", "--file", help="Alternate compose file")
    parser.add_argument("-d", "--dev", action="store_true", help="Use compose.dev.yml")
    parser.add_argument("--status-file", help="Write the result as JSON to PATH")
    if action == "check":
        parser.add_argument(
            "--availability-file", default=None,
            help="Where the check writes its result (default: state/package-available.json)",
        )
    else:
        parser.set_defaults(availability_file=None)
        parser.add_argument(
            "--restart-service", action="append", dest="restart_services", default=None,
            metavar="SERVICE", help="Service to restart (repeatable; default: web, worker and celery, where defined)",
        )
    if action in {"update", "rollback"}:
        parser.add_argument(
            "--backup", choices=("data", "full", "skip"),
            default=os.environ.get("COMPOSER_DLUX_BACKUP", "data").strip().lower() or "data",
            help=(
                "Pre-update DjangoLux backup the CLI takes in the stack before swapping: "
                "data (default; database), full (database and media) or skip. Not taken "
                "when DjangoLux handed the update over, because it backed up first."
            ),
        )
    else:
        parser.set_defaults(backup="skip")
    if action == "update":
        parser.add_argument(
            "--dry-run", action="store_true",
            help="Resolve and verify the release, but do not activate or restart it",
        )
        parser.add_argument(
            "--staged-wheel", default="", metavar="FILENAME",
            help="Apply a wheel already staged in the runtime volume's downloads/ (no network)",
        )
        parser.add_argument(
            "--staged-sha256", default="", metavar="HEX",
            help="The digest --staged-wheel must hash to; required with it",
        )
        parser.add_argument(
            "--retry-quarantined", action="store_true",
            help=(
                "Apply the --version an earlier failed update quarantined on this deployment "
                "(refused otherwise); a healthy retry clears the quarantine"
            ),
        )
    else:
        parser.set_defaults(dry_run=False, staged_wheel="", staged_sha256="", retry_quarantined=False)
    if action == "rollback":
        parser.add_argument(
            "--force", action="store_true",
            help=("Roll back although a staged release in between declares that older code "
                  "cannot run on its database schema (restore a pre-update backup first)"),
        )
    else:
        parser.set_defaults(force=False)
    parser.add_argument(
        # Set on the child composer this command starts when the runtime volume
        # is not mounted where it runs. Not for hand use: it turns the missing
        # volume back into the plain failure it is inside that container.
        "--no-delegate", action="store_true", help=argparse.SUPPRESS,
    )
    args = parser.parse_args(argv)
    args.action = action
    args.mode = "rollback" if action == "rollback" else "apply"
    args.check = action == "check"
    return args
