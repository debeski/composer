"""`dlux channel`: report the release channel or ask the DjangoLux worker to change it. Composer never writes the policy itself."""

from __future__ import annotations

import argparse
import os
import sys

from ..dlux_runtime import DluxRuntime
from .arguments import DEFAULT_RUNTIME_ROOT
from .availability import _installed_or_problem
from .stack_access import _without_the_runtime_volume


# --- `composer dlux channel` -------------------------------------------------
# Reporting and requesting only. Composer never writes the policy itself: the
# DjangoLux worker owns that file because it owns the database row it mirrors,
# and two writers of one policy is how a deployment ends up disagreeing with
# itself about which releases it may install.

def parse_dlux_channel_args(argv):
    parser = argparse.ArgumentParser(
        prog="composer dlux channel",
        description="Report or change the DjangoLux release channel for this deployment.",
    )
    parser.add_argument(
        "channel", nargs="?", default="", choices=["", "stable", "beta"],
        help="Channel to request. Omit to report the current one.",
    )
    parser.add_argument(
        "--runtime-root",
        default=os.environ.get("DLUX_UPDATE_RUNTIME_ROOT", DEFAULT_RUNTIME_ROOT),
        help="DjangoLux runtime volume root",
    )
    parser.add_argument("-f", "--file", help="Alternate compose file")
    parser.add_argument("-d", "--dev", action="store_true", help="Use compose.dev.yml")
    parser.add_argument("--no-delegate", action="store_true", help=argparse.SUPPRESS)
    args = parser.parse_args(argv)
    args.action = "channel"
    args.version = ""
    args.check = False
    args.mode = "apply"
    args.status_file = None
    args.availability_file = None
    return args


def run_dlux_channel(args, argv=None) -> int:
    from .. import dlux_channel

    runtime = DluxRuntime(args.runtime_root)
    if not runtime.exists():
        return _without_the_runtime_volume(args, argv)

    if args.channel:
        try:
            request = dlux_channel.request_channel(runtime.state_dir, args.channel)
        except dlux_channel.ChannelError as exc:
            print(f"✖ {exc}", file=sys.stderr)
            return 2
        except OSError as exc:
            print(f"✖ Could not write the channel request: {exc}", file=sys.stderr)
            return 2
        print(
            f"✔ Requested the {request['channel']} channel. The DjangoLux worker "
            "applies it on its next tick; re-run 'composer dlux channel' to confirm."
        )
        return 0

    status = dlux_channel.describe(runtime.state_dir)
    installed, verified, pointer_problem = _installed_or_problem(runtime)
    if pointer_problem:
        print(f"✖ {pointer_problem}", file=sys.stderr)
    print(f"Channel:   {status['channel']}")
    if installed:
        note = "" if verified else " (baked into the image, as recorded; not verified)"
        print(f"Installed: DjangoLux {installed}{note}")
    if status["pending"]:
        print(f"Pending:   {status['pending']} (requested, not yet applied by the worker)")
    if status["failed"]:
        print(f"✖ Last change failed: {status['failed']}", file=sys.stderr)
        return 1
    if status["error"]:
        print(f"✖ {status['error']}", file=sys.stderr)
        return 1
    return 1 if pointer_problem else 0
