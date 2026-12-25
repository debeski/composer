"""The processes that stay up inside the stack: agent watch, agent run and executor run."""

import argparse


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
