"""What the first words of a command line mean before any parser runs: removed commands, commands bound to the terminal, and where the global -f/-d options belong."""

from typing import Dict, List, Optional

from ..cli import update_self_options

# Commands whose whole point is the terminal they were typed in: they end with
# it. Everything else (deploys, updates, restarts, the resident roles) keeps
# running when the terminal closes and only stops on Ctrl+C.
TERMINAL_BOUND_COMMANDS = {"run", "migrate", "log", "logs"}
REMOVED_COMMANDS = {
    "--update": "update self",
    "update-self": "update self",
    "agent-check": "agent check",
    "agent-update": "agent update",
    "agent-restart": "agent restart",
    "agent-off": "agent off",
    "watch": "agent watch",
    "dlux-update": "dlux update",
    "enable-agent": "agent enable",
    "enable-executor": "executor enable",
}


def stop_on_sigterm() -> Dict[str, bool]:
    """Let `docker stop` end a resident role at once instead of killing it at the timeout (R2-073).

    PID 1 in a container ignores SIGTERM unless it handles it, so the pair sat
    out the whole stop timeout and was SIGKILLed, possibly mid-write. SIGTERM now
    stops the loop the way Ctrl+C does; the returned flag says it came.
    """
    import signal

    state = {"signalled": False}

    def _stop(signum, frame):
        state["signalled"] = True
        raise KeyboardInterrupt()

    try:
        signal.signal(signal.SIGTERM, _stop)
    except (OSError, ValueError, AttributeError):
        pass
    return state


def _group_usage(group: str, commands: List[str]) -> str:
    return f"Usage: composer {group} {{{'|'.join(commands)}}} ..."


def _normalize_leading_global_options(argv: List[str]) -> List[str]:
    """Move leading global -f/-d options behind the command they scope."""
    leading: List[str] = []
    rest = list(argv)
    while rest:
        token = rest[0]
        if token in {"-d", "--dev"}:
            leading.append(rest.pop(0))
            continue
        if token == "-f":
            if len(rest) < 2:
                return argv
            leading.extend(rest[:2])
            rest = rest[2:]
            continue
        if token.startswith("--file="):
            leading.append(rest.pop(0))
            continue
        if token == "--file":
            if len(rest) < 2:
                return argv
            leading.extend(rest[:2])
            rest = rest[2:]
            continue
        break
    if not leading or not rest:
        return argv
    if rest[0] in {"self", "agent", "executor", "dlux", "relay", "maintenance"}:
        if len(rest) < 2:
            return argv
        return rest[:2] + leading + rest[2:]
    return rest[:1] + leading + rest[1:]


def _update_self_args(argv: List[str]) -> Optional[List[str]]:
    """The arguments `update self` takes among `update ... self`, or None if they name more.

    Its own options (``--pin``, which wrapper 7 passes, ``--allow-downgrade``,
    ``--allow-unverified-composer``, ``-h``) pass through. Global -f/-d options
    may sit anywhere, since leading ones are moved behind the command. A deployer
    pull has no Compose file to scope, so they drop. A service name or an
    update option means more than the deployer, so it is refused.
    """
    accepted = update_self_options()
    kept: List[str] = []
    selves = 0
    index = 0
    while index < len(argv):
        token = argv[index]
        if token in {"-f", "--file"}:
            index += 2
            continue
        if token == "self":
            selves += 1
        elif token in accepted:
            kept.append(token)
        elif token not in {"-d", "--dev"} and not token.startswith("--file="):
            return None
        index += 1
    return kept if selves == 1 else None
