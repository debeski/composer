"""Which DjangoLux the project image bakes, read from a throwaway container, its label, or the executor. Unknown is '', never an error."""

from __future__ import annotations

import json
import os

from ..container_names import container_flags
from .stack_access import _launcher_for

# How DjangoLux's supervisor names the baked release: `DLUX_BAKED_VERSION`, else
# the image package's own version (`dlux.updater.supervisor.runtime_environment`).
BAKED_VERSION_SCRIPT = (
    "import os, dlux; print(os.environ.get('DLUX_BAKED_VERSION') or dlux.__version__)"
)


def _baked_version_probe(args):
    """``() -> str`` for the rollback: the DjangoLux baked into the project image.

    The runtime volume cannot answer this: it records the baked version only
    while the image copy is in force. A fresh `web` container started with
    `run --no-deps` and a plain `python` entrypoint has no supervisor, so no
    volume release on its path; it works while web is down and never starts db
    or redis. Any failure reads as ``''`` (unknown), never as an error.
    """

    def probe() -> str:
        from ..versions import try_parse

        try:
            launcher = _launcher_for(args)
            launcher.resolve_secrets()
            ok, out, _err = launcher.run_docker_compose(
                ["run", "--rm", "--no-deps", "--entrypoint", "python", "-T",
                 "web", "-c", BAKED_VERSION_SCRIPT],
                timeout=60,
            )
        except Exception:
            return ""
        lines = [line.strip() for line in str(out or "").splitlines() if line.strip()]
        if not ok or not lines or try_parse(lines[-1]) is None:
            return ""
        return lines[-1]

    return probe


def _once(probe):
    """``probe``, run at most once: one check needs the baked version in two places."""
    memo = []

    def once() -> str:
        if not memo:
            memo.append(probe())
        return memo[0]

    return once


def _baked_from_output(out) -> str:
    from ..versions import try_parse

    lines = [line.strip() for line in str(out or "").splitlines() if line.strip()]
    return lines[-1] if lines and try_parse(lines[-1]) is not None else ""


def read_baked_dlux(image: str) -> str:
    """The DjangoLux the local ``image`` bakes, or ``''``; never raises.

    ``BAKED_VERSION_SCRIPT`` in a throwaway container of the image, as `check`
    reads it (no network, no mounts, nothing pulled). Where Docker refuses to
    run one (the agent's read-only socket proxy), the image's baked-version
    label (``downgrade_guard.label_versions``) answers instead.
    """
    import subprocess

    from ..downgrade_guard import label_versions

    image = str(image or "").strip()
    if not image:
        return ""

    def docker(argv, timeout):
        try:
            proc = subprocess.run(["docker", *argv], capture_output=True, text=True, timeout=timeout)
        except (OSError, subprocess.SubprocessError):
            return None
        return proc.stdout if proc.returncode == 0 else None

    baked = _baked_from_output(docker(
        ["run", "--rm", "--pull", "never", "--network", "none", "--cap-drop", "ALL",
         "--security-opt", "no-new-privileges:true", *container_flags("image-check"), "--entrypoint", "python", image,
         "-c", BAKED_VERSION_SCRIPT],
        60,
    ))
    if baked:
        return baked
    out = docker(["image", "inspect", image, "--format", "{{json .Config.Labels}}"], 20)
    try:
        labels = json.loads((out or "").strip() or "null")
    except ValueError:
        labels = None
    return label_versions(labels).get("dlux", "") if isinstance(labels, dict) else ""


def resident_baked_probe(image: str = ""):
    """``() -> str`` for the resident agent's availability check (the Operations panel).

    It has no CLI arguments to start a ``web`` container from: it reads the
    project image the resident block names (``WEB_IMAGE``, else the Compose
    file's watched images). In an executor deployment the agent has no Docker
    API, so the executor reads it (``image_baked_dlux``). Any failure, an older
    executor included, reads as ``''`` (unknown), never as an error.
    """

    def probe() -> str:
        try:
            from .. import executor_client
            from ..watcher import _compose_check_images

            target = image or str(os.environ.get("WEB_IMAGE") or "").strip()
            if not target:
                found = _compose_check_images("")
                target = found[0] if found else ""
            if not target:
                return ""
            if executor_client.reads_via_executor():
                result = executor_client.read("image_baked_dlux", {"image": target})
                return _baked_from_output(result.get("baked_dlux_version"))
            return read_baked_dlux(target)
        except Exception:
            return ""

    return probe
