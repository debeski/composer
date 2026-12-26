"""Reaching the stack a dlux command works on: a launcher on its Compose files, and the re-run in a sibling container when the runtime volume is not mounted here."""

from __future__ import annotations

import sys


def _without_the_runtime_volume(args, argv) -> int:
    """The runtime root is a container path; find it and re-run there.

    The deployer CLI runs in a container (or on a host) with no runtime mount,
    which is not an error — it is the normal way an operator types this command.
    See composer/dlux_runtime_access.py for why the work goes to a sibling
    container rather than to a service of the stack.
    """
    if args.no_delegate:
        print(f"✖ No DjangoLux runtime volume at {args.runtime_root}.", file=sys.stderr)
        return 2
    from ..dlux_runtime_access import RuntimeVolumeError, delegate_dlux_update

    try:
        return delegate_dlux_update(args, list(argv or []))
    except RuntimeVolumeError as exc:
        print(f"✖ {exc}", file=sys.stderr)
        return 2


def _launcher_for(args):
    """A launcher on the Compose files ``args`` asks for (``-f``, ``-d``)."""
    from ..launcher import DockerComposeLauncher

    launcher = DockerComposeLauncher()
    launcher.compose_file = args.file
    launcher.dev_mode = args.dev
    launcher.resolve_active_compose_files()
    return launcher


def _active_files(args) -> list:
    return list(_launcher_for(args).active_compose_files)
