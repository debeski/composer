"""Group access to app data for DjangoLux images that run as a non-root uid.

DjangoLux images run as uid 10001 with primary group 0 (root): the
``permissions`` block of DjangoLux's runtime contract, and its
``dlux.mount_access`` gate, which this module mirrors. Data written while the
stack ran as root is ``root:root`` with directories at 0755, so that app could
read it but not create, delete or rename anything in it.

Composer grants what the app needs through group 0 and changes nothing else:

- Only modes change. The group changes only on an entry whose group is neither
  0 nor the app's, such as a file copied in from a workstation.
- Nothing is moved, renamed, deleted or rewritten; contents and mtimes stay.
  The one file Composer adds is ``.composer-keep`` in a named volume that is
  still empty after its containers were created (see ``KEEP_NAME``).
- Symlinks are never followed, other filesystems are not entered, and a regular
  file with more than one hard link is reported, never changed.
- Every change is recorded in a manifest under
  ``.xclude/composer-check/<UTC>/app-permissions/``;
  ``composer app-permissions revert <manifest>`` restores the previous modes.

Root ignores these bits, so a granted tree still works for the previous root
image, and the grant can run while the stack serves.

What the app needs per entry, on a mount any app service writes: directories
``rwx``; files ``r``; files on a ``logs`` mount ``rw`` (a log handler appends
and rotates). On the runtime volume the app writes only into the top-level
directories and the ``state/`` tree (``rwx`` directories); it replaces a file
there by renaming a new one over it, never by writing into it, so every file
needs only ``r``, and installed releases are only read. On a mount every app
service reads only: directories ``r-x``, files ``r``. DjangoLux's
``dlux.mount_access`` applies the same rule.

The walk runs in a short-lived container from Composer's own image with only
the capabilities it needs (none for a scan beyond reading) and no network: the
CLI and the executor reach named volumes only through Docker.
"""

from __future__ import annotations

import argparse
import errno
import gzip
import json
import os
import stat
import sys
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Dict, Iterator, List, Optional, Tuple

from .volume_files import open_folder, opened_folder, share

APP_UID = 10001
APP_GID = 0
RUNTIME_ROOT = "/opt/dlux-runtime"
SIBLING_ROOT = "/composer-app-data"
SIBLING_MANIFEST = "/composer-manifest"
MANIFEST_NAME = "app-permissions.tsv.gz"
QUICK_DEPTH = 2
SAMPLE_LIMIT = 20
WALK_TIMEOUT = 6 * 3600

READ, WRITE, SEARCH = 4, 2, 1
#: DjangoLux's ``mount_access`` gate exits with this when the app cannot use its data.
GATE_EXIT = 78
DOCKER_SOCKET = "/var/run/docker.sock"

#: Docker fills a named volume from the image's mount point whenever it creates a
#: container that mounts the volume while the volume is empty, and gives the
#: volume's root that mount point's owner and mode again. On an image whose mount
#: point is root 0755 that undoes the grant at the next ``up`` that creates or
#: recreates a container, ``compose run`` or force-recreate. A volume that holds
#: one entry is never filled again, so a grant on a still-empty volume adds this
#: file.
KEEP_NAME = ".composer-keep"
KEEP_TEXT = (
    "Composer keeps this volume from being empty. Docker resets an empty volume's root to the\n"
    "image's mount point (owner and mode) each time it creates a container that mounts it, which\n"
    "would take back the app's group access. Leave this file; see Composer's docs/app-permissions.md.\n"
)
#: Every walk container carries this label (value: the Compose project), so one
#: whose deployer was killed before Docker removed it is cleared on the next run.
WALK_LABEL = "io.dlux.composer.app-permissions"

# The runtime contract's 0775 directories and 0664 files: composer-agent (uid 0,
# no capabilities) and a non-root app reach each other's entries through group 0.
SHARED_UMASK = 0o002
SHARED_FILE_MODE = 0o664


def share_runtime_dirs(*paths) -> None:
    """Give group 0 write on runtime-volume directories this process owns.

    A fresh volume's root is created by Docker at 0755, owned by root; the
    resident agent owns it and may open it to the app. Anything it does not own
    is left to ``check --fix``.
    """
    for path in paths:
        share(path)


@dataclass
class Target:
    label: str
    kind: str  # "bind" | "volume"
    source: str  # host path, or the Docker-level volume name
    role: str  # "data" | "logs" | "runtime"
    read_only: bool


# ── identity ────────────────────────────────────────────────────────────────


def parse_user(value: str) -> Tuple[str, Optional[int], Optional[int]]:
    """Read an image's ``Config.User``: ``("root"|"user"|"named", uid, gid)``.

    An empty or ``0`` user is root. ``uid:gid`` and a bare ``uid`` (Docker then
    uses group 0 for a uid without a passwd entry, which is what DjangoLux
    images use) are numeric. A name cannot be resolved without the image's
    passwd file, so it is reported rather than guessed.
    """
    raw = str(value or "").strip()
    if not raw:
        return "root", 0, 0
    user, _, group = raw.partition(":")
    if user in {"0", "root"}:
        return "root", 0, 0
    if not user.isdigit() or (group and not group.isdigit()):
        return "named", None, None
    return "user", int(user), int(group) if group else 0


# ── discovery ───────────────────────────────────────────────────────────────


def _mounts(spec: dict) -> Iterator[Tuple[str, str, str, bool]]:
    for entry in spec.get("volumes") or []:
        if isinstance(entry, dict):
            yield (
                str(entry.get("type") or "volume"),
                str(entry.get("source") or ""),
                str(entry.get("target") or ""),
                bool(entry.get("read_only")),
            )
            continue
        parts = str(entry).split(":")
        if len(parts) < 2:
            continue
        source, target = parts[0], parts[1]
        kind = "bind" if source.startswith((".", "/", "~")) else "volume"
        yield kind, source, target, len(parts) > 2 and "ro" in parts[2].split(",")


_APP_ROLES = ("web", "worker")


def service_image(config: dict, name: str) -> str:
    """The image ``up`` runs for service ``name``.

    A service with only a ``build`` section (development mode resets ``image:``
    and builds) has no ``image`` in the resolved config; Compose tags what it
    builds ``<project>-<service>``, so that is the image to read.
    """
    spec = (config.get("services") or {}).get(name)
    if not isinstance(spec, dict):
        return ""
    if spec.get("image"):
        return str(spec["image"])
    if spec.get("build") and config.get("name"):
        return f"{config['name']}-{name}".lower()
    return ""


def _image_key(spec) -> Optional[Tuple[str, str]]:
    """What makes two services run the same app: one image, or one build."""
    if not isinstance(spec, dict):
        return None
    if spec.get("image"):
        return ("image", str(spec["image"]))
    build = spec.get("build")
    if isinstance(build, str):
        build = {"context": build}
    if isinstance(build, dict) and build:
        return ("build", json.dumps(build, sort_keys=True, default=str))
    return None


def _app_role(config: dict) -> str:
    for name in _APP_ROLES:
        if service_image(config, name):
            return name
    return ""


def app_image(config: dict) -> str:
    role = _app_role(config)
    return service_image(config, role) if role else ""


def app_services(config: dict) -> List[str]:
    """Every service running the app: the same image as web/worker, or the same build.

    Built services get one image name each (``<project>-web``,
    ``<project>-worker``), so matching on the image name alone would leave the
    worker's mounts out in development mode.
    """
    role = _app_role(config)
    if not role:
        return []
    services = config.get("services") or {}
    key = _image_key(services.get(role))
    return sorted(
        name for name, spec in services.items()
        if key is not None and _image_key(spec) == key
    )


def _role(container_target: str) -> str:
    target = container_target.rstrip("/")
    if target == RUNTIME_ROOT:
        return "runtime"
    if os.path.basename(target) == "logs":
        return "logs"
    return "data"


def discover_targets(config: dict, project_dir: str) -> List[Target]:
    """Every bind source and named volume an app service mounts, once each."""
    from .dlux_runtime_access import qualified_volume_name

    project = os.path.abspath(project_dir)
    found: Dict[Tuple[str, str], Target] = {}
    for name in app_services(config):
        spec = config["services"][name]
        for kind, source, target, read_only in _mounts(spec):
            if kind not in {"bind", "volume"} or not source or not target:
                continue
            if kind == "bind":
                source = os.path.abspath(source)
                if source in {DOCKER_SOCKET, project} or project.startswith(source.rstrip("/") + "/"):
                    continue
                relative = os.path.relpath(source, project)
                label = f"./{relative}" if not relative.startswith("..") else source
            else:
                short = source
                source = qualified_volume_name(config, short)
                label = f"volume {short}"
            key = (kind, source)
            role = _role(target)
            if key in found:
                existing = found[key]
                existing.read_only = existing.read_only and read_only
                if existing.role == "data":
                    existing.role = role
                continue
            found[key] = Target(label=label, kind=kind, source=source, role=role, read_only=read_only)
    return [found[key] for key in sorted(found)]


# ── the rule ────────────────────────────────────────────────────────────────


def allowed(st, uid: int, gid: int, want: int) -> bool:
    if uid == 0:
        return True
    if st.st_uid == uid:
        bits = (st.st_mode >> 6) & 7
    elif st.st_gid == gid:
        bits = (st.st_mode >> 3) & 7
    else:
        bits = st.st_mode & 7
    return bits & want == want


def needs(st, role: str, read_only: bool, parts: Tuple[str, ...] = ()) -> int:
    """The bits the app needs on one entry; ``parts`` is its path below the mount root."""
    is_dir = stat.S_ISDIR(st.st_mode)
    if read_only:
        return READ | SEARCH if is_dir else READ
    if role == "runtime":
        if is_dir:
            writes = len(parts) <= 1 or parts[:1] == ("state",)
            return READ | WRITE | SEARCH if writes else READ | SEARCH
        return READ
    if is_dir:
        return READ | WRITE | SEARCH
    return READ | WRITE if role == "logs" else READ


def planned(st, uid: int, gid: int, want: int) -> Optional[Tuple[Optional[int], int]]:
    """``(new_gid or None, new_mode)`` that grants ``want``, or None when nothing is needed."""
    if allowed(st, uid, gid, want):
        return None
    mode = stat.S_IMODE(st.st_mode)
    if st.st_uid == uid:
        return None, mode | (want << 6)
    return (None if st.st_gid == gid else gid), mode | (want << 3)


def _describe(want: int) -> str:
    return "".join(letter for bit, letter in ((READ, "r"), (WRITE, "w"), (SEARCH, "x")) if want & bit)


def walk(root: str, max_depth: Optional[int] = None) -> Iterator[Tuple[str, os.stat_result, int, str]]:
    """``(path below root, stat, folder, name)`` of ``root`` and what is below it.

    Never follows links or leaves its filesystem: ``folder`` is the descriptor of the folder that holds ``name``,
    opened one name after the other from ``root`` and valid until the next entry is asked for.
    """
    name = os.path.basename(root.rstrip("/")) or "."
    try:
        with opened_folder(os.path.realpath(os.path.dirname(root.rstrip("/")) or ".")) as above:
            top = os.stat(name, dir_fd=above, follow_symlinks=False)
            yield ".", top, above, name
            if not stat.S_ISDIR(top.st_mode):
                return
            stack = [((), 0)]
            while stack:
                parts, depth = stack.pop()
                if max_depth is not None and depth >= max_depth:
                    continue
                try:
                    folder = _below(above, (name, *parts))
                except OSError:
                    continue
                try:
                    for entry in sorted(_listed(folder)):
                        try:
                            st = os.stat(entry, dir_fd=folder, follow_symlinks=False)
                        except OSError:
                            continue
                        if st.st_dev != top.st_dev:
                            continue
                        yield "/".join((*parts, entry)), st, folder, entry
                        if stat.S_ISDIR(st.st_mode):
                            stack.append(((*parts, entry), depth + 1))
                finally:
                    os.close(folder)
    except OSError:
        return


def _below(folder: int, names) -> int:
    """A descriptor of ``names`` below ``folder``, none of them followed when it is a link."""
    opened = os.dup(folder)
    for name in names:
        try:
            deeper = open_folder(name, opened)
        finally:
            os.close(opened)
        opened = deeper
    return opened


def _listed(folder: int) -> List[str]:
    try:
        return os.listdir(folder)
    except OSError:
        return []


# ── inside the sibling container ────────────────────────────────────────────


def _grant(folder: int, name: str, seen: os.stat_result, gid: Optional[int], mode: int) -> None:
    """Group and mode of the very entry that was looked at: its name can mean another file by now."""
    if not hasattr(os, "O_PATH"):  # Not Linux: the containers are, a test run may not be.
        if gid is not None:
            os.chown(name, -1, gid, dir_fd=folder, follow_symlinks=False)
        os.chmod(name, mode, dir_fd=folder, follow_symlinks=False)
        return
    entry = os.open(name, os.O_PATH | os.O_NOFOLLOW | os.O_CLOEXEC, dir_fd=folder)
    try:
        now = os.fstat(entry)
        if (now.st_dev, now.st_ino) != (seen.st_dev, seen.st_ino):
            raise OSError(errno.ESTALE, "it was replaced meanwhile")
        # O_PATH needs no right to read the entry, which is changed by its name under /proc.
        target = f"/proc/self/fd/{entry}"
        if gid is not None:
            os.chown(target, -1, gid)
        os.chmod(target, mode)
    finally:
        os.close(entry)


def process_target(spec: dict, *, apply: bool, uid: int, gid: int, depth: Optional[int], manifest=None) -> dict:
    root = spec["path"]
    summary = {
        "label": spec["label"], "entries": 0, "wrong": 0, "changed": 0,
        "hardlinks": 0, "errors": 0, "kept": 0, "sample": [], "failed": [],
    }
    if spec.get("host"):
        summary["host"] = spec["host"]
    if not os.path.lexists(root):
        summary["missing"] = True
        return summary
    empty = spec.get("kind") == "volume" and _is_empty_dir(root)
    if empty:
        summary["empty"] = True
    for relative, st, folder, name in walk(root, depth):
        summary["entries"] += 1
        if stat.S_ISLNK(st.st_mode):
            continue
        parts = () if relative == "." else tuple(relative.split(os.sep))
        want = needs(st, spec["role"], spec["read_only"], parts)
        change = planned(st, uid, gid, want)
        if change is None:
            continue
        summary["wrong"] += 1
        new_gid, new_mode = change
        if len(summary["sample"]) < SAMPLE_LIMIT:
            summary["sample"].append({
                "path": relative,
                "kind": "dir" if stat.S_ISDIR(st.st_mode) else "file",
                "owner": f"{st.st_uid}:{st.st_gid}",
                "mode": f"{stat.S_IMODE(st.st_mode):04o}",
                "needs": _describe(want),
            })
        if not apply:
            continue
        if stat.S_ISREG(st.st_mode) and st.st_nlink > 1:
            summary["hardlinks"] += 1
            continue
        try:
            _grant(folder, name, st, new_gid, new_mode)
        except OSError as exc:
            summary["errors"] += 1
            if len(summary["failed"]) < SAMPLE_LIMIT:
                summary["failed"].append({
                    "path": relative,
                    "kind": "dir" if stat.S_ISDIR(st.st_mode) else "file",
                    "owner": f"{st.st_uid}:{st.st_gid}",
                    "mode": f"{stat.S_IMODE(st.st_mode):04o}",
                    "needs": _describe(want),
                    "error": exc.strerror or str(exc),
                    "errno": exc.errno or 0,
                })
            continue
        summary["changed"] += 1
        if manifest is not None:
            manifest.write(
                "\t".join([
                    spec["label"], relative, f"{st.st_uid}:{st.st_gid}", f"{stat.S_IMODE(st.st_mode):04o}",
                    str(gid if new_gid is not None else st.st_gid), f"{new_mode:04o}",
                ]) + "\n"
            )
    if apply and empty and spec.get("keep") and not spec.get("read_only") and _is_empty_dir(root):
        if _write_keep(root):
            summary["kept"] = 1
        else:
            summary["errors"] += 1
            summary["failed"].append({
                "path": KEEP_NAME, "kind": "file", "owner": "-", "mode": "-", "needs": "r",
                "error": "could not be created", "errno": 0,
            })
    return summary


def _is_empty_dir(path: str) -> bool:
    try:
        if not stat.S_ISDIR(os.lstat(path).st_mode):
            return False
        with os.scandir(path) as entries:
            return next(entries, None) is None
    except OSError:
        return False


def _write_keep(root: str) -> bool:
    """``KEEP_NAME`` in ``root``: root-owned, 0664 (group 0 reads it, as the gate wants)."""
    try:
        descriptor = os.open(
            os.path.join(root, KEEP_NAME),
            os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0),
            SHARED_FILE_MODE,
        )
    except FileExistsError:
        return True
    except OSError:
        return False
    try:
        os.fchmod(descriptor, SHARED_FILE_MODE)
        os.write(descriptor, KEEP_TEXT.encode("utf-8"))
    finally:
        os.close(descriptor)
    return True


def revert_target(spec: dict, rows: List[List[str]]) -> dict:
    """Put back the recorded mode and group, only where the entry still has the granted ones."""
    root = spec["path"]
    summary = {"label": spec["label"], "reverted": 0, "skipped": 0, "errors": 0}
    for row in rows:
        _label, relative, old_owner, old_mode, new_gid, new_mode = row
        names = [] if relative == "." else relative.split("/")
        if any(name in ("", ".", "..") for name in names):
            summary["skipped"] += 1
            continue
        names = [os.path.basename(root.rstrip("/")) or ".", *names]
        try:
            with opened_folder(os.path.realpath(os.path.dirname(root.rstrip("/")) or ".")) as above:
                folder = _below(above, names[:-1])
        except OSError:  # A link or nothing stands where a folder was: this entry is not the one that was granted.
            summary["skipped"] += 1
            continue
        try:
            summary[_reverted(folder, names[-1], int(old_owner.partition(":")[2]), int(old_mode, 8), int(new_gid), int(new_mode, 8))] += 1
        finally:
            os.close(folder)
    return summary


def _reverted(folder: int, name: str, old_gid: int, old_mode: int, new_gid: int, new_mode: int) -> str:
    try:
        st = os.stat(name, dir_fd=folder, follow_symlinks=False)
    except OSError:
        return "skipped"
    if stat.S_ISLNK(st.st_mode) or stat.S_IMODE(st.st_mode) != new_mode or st.st_gid != new_gid:
        return "skipped"
    try:
        _grant(folder, name, st, old_gid if old_gid != st.st_gid else None, old_mode)
    except OSError:
        return "errors"
    return "reverted"


class _LazyManifest:
    """Opened on the first change, so a grant that changes nothing leaves no file."""

    def __init__(self, path: str):
        self.path = path
        self.stream = None

    def write(self, line: str) -> None:
        if self.stream is None:
            self.stream = gzip.open(self.path, "wt", encoding="utf-8")
        self.stream.write(line)

    def close(self) -> None:
        if self.stream is not None:
            self.stream.close()


def run_sibling(argv: List[str]) -> int:
    """``composer app-permissions scan|apply|revert --spec JSON``, inside the sibling."""
    parser = argparse.ArgumentParser(prog="composer app-permissions")
    parser.add_argument("action", choices=["scan", "apply", "revert"])
    parser.add_argument("--spec", required=True)
    args = parser.parse_args(argv)
    spec = json.loads(args.spec)
    uid, gid, depth = int(spec["uid"]), int(spec["gid"]), spec.get("depth")
    results = []
    if args.action == "revert":
        rows: Dict[str, List[List[str]]] = {}
        with gzip.open(os.path.join(SIBLING_MANIFEST, spec["manifest"]), "rt", encoding="utf-8") as stream:
            for line in stream:
                fields = line.rstrip("\n").split("\t")
                if len(fields) == 6:
                    rows.setdefault(fields[0], []).append(fields)
        for target in spec["targets"]:
            results.append(revert_target(target, rows.get(target["label"], [])))
    else:
        apply = args.action == "apply"
        manifest = _LazyManifest(os.path.join(SIBLING_MANIFEST, spec["manifest"])) if apply and spec.get("manifest") else None
        try:
            for target in spec["targets"]:
                results.append(process_target(target, apply=apply, uid=uid, gid=gid, depth=depth, manifest=manifest))
        finally:
            if manifest is not None:
                manifest.close()
    print(json.dumps({"targets": results}, sort_keys=True))
    return 1 if any(item.get("errors") for item in results) else 0


# ── on the host side (CLI or executor) ──────────────────────────────────────


class PermissionsError(RuntimeError):
    pass


def image_identity(runner, image: str) -> Tuple[str, Optional[int], Optional[int]]:
    """``parse_user`` of the local image, or ``("unknown", None, None)`` when it is not here."""
    ok, out, _err = runner(["docker", "image", "inspect", image, "--format", "{{.Config.User}}"], timeout=20)
    if not ok:
        return "unknown", None, None
    return parse_user(out.strip())


def _volume_exists(runner, name: str) -> bool:
    ok, _out, _err = runner(["docker", "volume", "inspect", name], timeout=20)
    return ok


def sibling_command(
    targets: List[Tuple[Target, bool]],
    *,
    image: str,
    action: str,
    uid: int,
    gid: int,
    depth: Optional[int],
    manifest_dir: Optional[str] = None,
    manifest_name: Optional[str] = None,
    keep_empty: bool = False,
    owner: str = "",
) -> List[str]:
    """``docker run`` for the walk. ``targets`` pairs each target with whether it may be created.

    ``keep_empty`` has a grant put ``KEEP_NAME`` in each writable named volume
    that is still empty; ``owner`` is the value of ``WALK_LABEL``.
    """
    writes = action in {"apply", "revert"}
    command = [
        "docker", "run", "--rm", "--label", f"{WALK_LABEL}={owner or 'composer'}",
        "--network", "none", "--user", "0:0",
        "--cap-drop", "ALL", "--cap-add", "DAC_READ_SEARCH",
        "--security-opt", "no-new-privileges:true",
    ]
    if writes:
        command += ["--cap-add", "FOWNER", "--cap-add", "CHOWN"]
    specs = []
    for index, (target, create) in enumerate(targets):
        path = f"{SIBLING_ROOT}/{index}"
        if target.kind == "bind" and create:
            # `-v` creates a missing host directory, as `compose up` would; the
            # walk then grants the app group access to it.
            command += ["-v", f"{target.source}:{path}:rw"]
        else:
            mount = f"type={target.kind},source={target.source},target={path}"
            command += ["--mount", mount if writes else mount + ",readonly"]
        entry = {
            "path": path, "label": target.label, "role": target.role, "read_only": target.read_only,
            "kind": target.kind,
        }
        if target.kind == "bind":
            entry["host"] = target.source
        if keep_empty and action == "apply" and target.kind == "volume" and not target.read_only:
            entry["keep"] = True
        specs.append(entry)
    if manifest_dir:
        command += ["-v", f"{manifest_dir}:{SIBLING_MANIFEST}:rw"]
    spec = {"uid": uid, "gid": gid, "depth": depth, "targets": specs}
    if manifest_name:
        spec["manifest"] = manifest_name
    command += [image, "app-permissions", action, "--spec", json.dumps(spec, sort_keys=True)]
    return command


def run(
    launcher,
    action: str,
    *,
    uid: int = APP_UID,
    gid: int = APP_GID,
    depth: Optional[int] = None,
    project_dir: Optional[str] = None,
    revert_manifest: Optional[str] = None,
    keep_empty: bool = False,
) -> dict:
    """Scan, grant or revert app-data access for this stack; returns the summary.

    ``keep_empty`` (a grant only) adds ``KEEP_NAME`` to each writable named
    volume that is still empty. Pass it only once the app's containers exist,
    so Docker has already filled each volume from the image.

    Missing named volumes are left alone here: ``ensure_for_image`` has Compose
    create them before a start, and a ``docker run`` mount would create one
    without Compose's labels or the image's content. A missing bind directory is
    reported by a scan and created by a grant, which then makes it usable to the
    app.
    """
    from .dlux_runtime_access import self_image

    project = os.path.abspath(project_dir or os.getcwd())
    config = launcher.compose_config_json()
    if not config:
        raise PermissionsError(
            "Could not read the compose configuration."
            + (f"\n{launcher.last_runtime_diagnostic}" if getattr(launcher, "last_runtime_diagnostic", "") else "")
        )
    chosen: List[Tuple[Target, bool]] = []
    missing: List[str] = []
    for target in discover_targets(config, project):
        if target.kind == "volume":
            if not _volume_exists(launcher.run_command, target.source):
                continue
            chosen.append((target, False))
            continue
        visible = project == target.source or target.source.startswith(project + "/")
        if visible and not os.path.exists(target.source):
            if action == "apply":
                chosen.append((target, True))
            else:
                missing.append(target.label)
            continue
        chosen.append((target, False))
    summary = {"action": action, "uid": uid, "gid": gid, "targets": [], "missing": missing, "manifest": ""}
    if not chosen:
        return summary

    manifest_dir = manifest_name = None
    if action == "apply":
        stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
        manifest_dir = os.path.join(project, ".xclude", "composer-check", stamp, "app-permissions")
        manifest_name = MANIFEST_NAME
    elif action == "revert":
        manifest_path = os.path.abspath(str(revert_manifest or ""))
        manifest_dir, manifest_name = os.path.dirname(manifest_path), os.path.basename(manifest_path)

    owner = str(config.get("name") or project)
    clear_leftover_walks(launcher.run_command, owner)
    command = sibling_command(
        chosen, image=self_image(launcher.run_command), action=action, uid=uid, gid=gid,
        depth=depth, manifest_dir=manifest_dir, manifest_name=manifest_name,
        keep_empty=keep_empty, owner=owner,
    )
    ok, out, err = launcher.run_command(command, timeout=WALK_TIMEOUT)
    lines = [line for line in out.splitlines() if line.strip().startswith("{")]
    if not lines:
        raise PermissionsError(
            "The permissions walk did not report back."
            + (f"\n{(err or out).strip()[-1500:]}" if (err or out).strip() else "")
        )
    summary["targets"] = json.loads(lines[-1]).get("targets", [])
    if action == "apply" and any(item.get("changed") for item in summary["targets"]):
        summary["manifest"] = os.path.join(manifest_dir, manifest_name)
    summary["ok"] = ok
    return summary


def clear_leftover_walks(runner, owner: str) -> List[str]:
    """Remove this project's walk containers that never started or already exited.

    ``docker run --rm`` removes its container when the walk ends; a deployer
    killed between Docker's create and start leaves it ``created``, with no
    Compose label for anything else to find it by. A running walk is left alone.
    """
    removed: List[str] = []
    for status in ("created", "exited", "dead"):
        ok, out, _err = runner(
            ["docker", "ps", "-aq", "--filter", f"label={WALK_LABEL}={owner}", "--filter", f"status={status}"],
            timeout=20,
        )
        if ok and out.split():
            gone, _out, _err = runner(["docker", "rm", "-f", *out.split()], timeout=60)
            if gone:
                removed += out.split()
    return removed


def totals(summary: dict) -> Dict[str, int]:
    keys = ("entries", "wrong", "changed", "hardlinks", "errors", "reverted", "skipped", "kept")
    return {key: sum(int(item.get(key) or 0) for item in summary.get("targets", [])) for key in keys}


def examples(summary: dict, limit: int = 3) -> str:
    shown = []
    for item in summary.get("targets", []):
        for entry in item.get("sample", []):
            path = item["label"] if entry["path"] == "." else f"{item['label'].rstrip('/')}/{entry['path']}"
            shown.append(f"{path} ({entry['kind']} {entry['owner']} {entry['mode']}, needs {entry['needs']})")
            if len(shown) >= limit:
                return "; ".join(shown)
    return "; ".join(shown)


def _quote(path: str) -> str:
    import shlex

    return shlex.quote(path)


def failures(summary: dict, limit: int = 3) -> str:
    """The entries a grant could not change: path, owner and mode, what it needs, and why."""
    shown = []
    for item in summary.get("targets", []):
        for entry in item.get("failed", []):
            path = item["label"] if entry["path"] == "." else f"{item['label'].rstrip('/')}/{entry['path']}"
            shown.append(
                f"{path} ({entry['kind']} {entry['owner']} {entry['mode']}, needs {entry['needs']}: {entry['error']})"
            )
            if len(shown) >= limit:
                return "; ".join(shown)
    return "; ".join(shown)


def host_commands(summary: dict, gid: int = APP_GID, limit: int = 3) -> List[str]:
    """What to run on the host for the entries a grant could not change.

    A bind mount's folder is the host's own: on Docker Desktop, or a filesystem
    that refuses a container's chmod, only the host can change it. A named
    volume lives on Docker's disk, where the walk runs as root; a refusal there
    is the volume driver's.
    """
    commands: List[str] = []
    for item in summary.get("targets", []):
        host = item.get("host")
        for entry in item.get("failed", []):
            if host:
                path = host if entry["path"] == "." else os.path.join(host, entry["path"])
                group = entry["owner"].partition(":")[2]
                if group not in {"0", str(gid), "-"}:
                    commands.append(f"sudo chgrp {gid} {_quote(path)}")
                bits = entry["needs"].replace("x", "X") if entry["kind"] == "dir" else entry["needs"]
                commands.append(f"sudo chmod g+{bits} {_quote(path)}")
            else:
                commands.append(
                    f"check the volume driver of {item['label']}: it refused root's chmod ({entry['error']})"
                )
            if len(commands) >= limit:
                return list(dict.fromkeys(commands))
    return list(dict.fromkeys(commands))


def refusal(summary: dict, uid: int, gid: int, then: str, outcome: str = "") -> str:
    """Why a grant failed, entry by entry, and what to run on the host instead."""
    counts = totals(summary)
    errors = counts["errors"] or 1
    text = (
        f"Could not give uid {uid} (gid {gid}) access to {errors} entr{'y' if errors == 1 else 'ies'} "
        f"of the app's data{outcome}"
    )
    detail = failures(summary)
    if detail:
        text += f": {detail}"
    commands = host_commands(summary, gid)
    if commands:
        text += ". On the host, run: " + "; ".join(commands) + f"; then {then}"
    return text + "."


def _project_containers(runner, project: str) -> List[Tuple[str, str]]:
    """``[(id, service)]`` of the project's service containers (one-off ``run`` containers excluded)."""
    ok, out, _err = runner(
        ["docker", "ps", "-a", "--no-trunc", "--filter", f"label=com.docker.compose.project={project}",
         "--filter", "label=com.docker.compose.oneoff=False",
         "--format", '{{.ID}} {{.Label "com.docker.compose.service"}} {{.Names}}'],
        timeout=20,
    )
    if not ok:
        raise PermissionsError("docker ps failed")
    rows = []
    for line in out.splitlines():
        parts = line.split()
        # Compose names init containers <project>-<service>-pre_start-<n>.
        if len(parts) == 3 and "-pre_start-" not in parts[2] and "-post_start-" not in parts[2]:
            rows.append((parts[0], parts[1]))
    return rows


def converge_app_containers(launcher, config: dict) -> Tuple[bool, str]:
    """Create or recreate, without starting, the app containers ``up`` would create or recreate.

    No ``--no-recreate`` and no ``--force-recreate``: Compose decides as ``up``
    does (a changed definition or image), so a container that is current, and
    running, is left as it is. ``(ok, detail)``.
    """
    services = app_services(config)
    if not services:
        return True, ""
    ok, out, err = launcher.run_docker_compose(
        ["up", "--no-start", "--no-deps", *services], timeout=CREATE_TIMEOUT,
    )
    return ok, "" if ok else (err or out or "").strip()[-1500:]


def missing_app_containers(launcher, config: dict) -> List[str]:
    """The app services that have no container yet (all of them when Docker cannot say)."""
    services = app_services(config)
    project = str(config.get("name") or "")
    if not services:
        return []
    if not project:
        return services
    try:
        present = {service for _id, service in _project_containers(launcher.run_command, project)}
    except PermissionsError:
        return services
    return [service for service in services if service not in present]


def restart_refused(launcher, config: dict, *, exited: bool = False) -> List[str]:
    """Restart the app containers a refused start left looping, after a grant.

    A container in Docker's restart backoff keeps its definition, so ``up``
    leaves it alone and the health check reads the old loop. ``docker restart``
    starts it again at once on the data the grant fixed; restarting creates no
    container, so Docker does not refill a volume. ``exited`` also starts the
    app containers that stopped on the gate's exit 78 (for ``check --fix``,
    where no ``up`` follows). Returns the services restarted.
    """
    services = set(app_services(config))
    project = str(config.get("name") or "")
    if not services or not project:
        return []
    try:
        rows = [(cid, service) for cid, service in _project_containers(launcher.run_command, project)
                if service in services]
    except PermissionsError:
        return []
    if not rows:
        return []
    ok, out, _err = launcher.run_command(
        ["docker", "inspect", "--format", "{{.Id}} {{.State.Status}} {{.State.Restarting}} {{.State.ExitCode}}",
         *[cid for cid, _service in rows]],
        timeout=20,
    )
    if not ok:
        return []
    states = {}
    for line in out.splitlines():
        parts = line.split()
        if len(parts) == 4:
            states[parts[0]] = parts[1:]
    chosen = []
    for cid, service in rows:
        status, restarting, code = states.get(cid, ("", "", ""))
        if restarting == "true" or status == "restarting" or (exited and status == "exited" and code == str(GATE_EXIT)):
            chosen.append((cid, service))
    if not chosen:
        return []
    ok, _out, _err = launcher.run_command(["docker", "restart", *[cid for cid, _service in chosen]], timeout=180)
    return sorted({service for _cid, service in chosen}) if ok else []


def _compose(launcher, args: List[str]) -> Tuple[bool, str, str]:
    """A compose pull or build through the launcher, with the same env (and progress) ``up`` gets."""
    stream = getattr(launcher, "run_docker_compose_streaming", None)
    emit = getattr(launcher, "emit_pull_progress", None)
    if stream is None or emit is None:
        return launcher.run_docker_compose(args)
    progress = getattr(launcher, "pull_progress", None)
    if progress is not None:
        progress.reset()
    label = "Pull" if args[0] == "pull" else "Build"
    return stream(args, progress_callback=lambda line: emit(label, line))


def fetch_app_image(launcher, config: dict, image: str) -> Tuple[str, Optional[int], Optional[int], str]:
    """``image_identity`` of the image ``up`` is about to run, fetching it first when needed.

    ``up`` pulls an image that is not on the host and builds one with ``--build``,
    then recreates at once, so reading only what is local would grant for the
    wrong user, or for none. The app services are pulled (or built, for those
    with a ``build`` section) here instead, the way ``up`` would get them. The
    last item is the pull or build output when the image still cannot be read.
    """
    services = app_services(config)
    specs = config.get("services") or {}
    buildable = [name for name in services if isinstance(specs.get(name), dict) and specs[name].get("build")]
    if buildable and getattr(launcher, "build_images", False):
        ok, out, err = _compose(launcher, ["build", *buildable])
        if not ok:
            return "unknown", None, None, (err or out).strip()
    kind, uid, gid = image_identity(launcher.run_command, image)
    if kind != "unknown" or not services:
        return kind, uid, gid, ""
    pull = ["pull", "--ignore-pull-failures"] if buildable else ["pull"]
    ok, out, err = _compose(launcher, [*pull, *services])
    detail = (err or out).strip()
    kind, uid, gid = image_identity(launcher.run_command, image)
    if kind == "unknown" and buildable:
        ok, out, err = _compose(launcher, ["build", *buildable])
        detail = (err or out).strip()
        kind, uid, gid = image_identity(launcher.run_command, image)
    return kind, uid, gid, detail if kind == "unknown" else ""


#: Seconds Compose may take to create the app services' containers and volumes.
CREATE_TIMEOUT = 900


def missing_app_volumes(launcher, config: dict, project_dir: Optional[str] = None) -> List[str]:
    """The named volumes an app service mounts that Docker has not created yet."""
    project = os.path.abspath(project_dir or os.getcwd())
    return [
        target.label for target in discover_targets(config, project)
        if target.kind == "volume" and not _volume_exists(launcher.run_command, target.source)
    ]


def create_app_volumes(launcher, config: dict) -> Tuple[bool, str]:
    """Have Compose create the app services' missing containers, and with them their missing volumes.

    Docker fills a new named volume from the image's mount point when the first
    container that mounts it is created, and gives the volume's root that mount
    point's owner and mode. A plain ``USER 10001:0`` image has root 0755 mount
    points, so a volume first created by ``up`` refuses the app at its first
    start. Creating the app services' containers first (``up --no-start
    --no-deps --no-recreate``: nothing starts, no other service is created, and a
    container that exists is left as it is, so a running stack keeps serving if
    the grant then fails) lets Docker do that fill, with Compose's own labels on
    the volumes, before the grant; ``up`` then starts these same containers.
    ``(ok, detail)``.
    """
    services = app_services(config)
    if not services:
        return True, ""
    ok, out, err = launcher.run_docker_compose(
        ["up", "--no-start", "--no-deps", "--no-recreate", *services], timeout=CREATE_TIMEOUT,
    )
    return ok, "" if ok else (err or out or "").strip()[-1500:]


def ensure_for_image(launcher, image: str, config: Optional[dict] = None) -> Tuple[bool, str]:
    """Before ``up``: grant the image's non-root uid what it needs, or refuse.

    A root image needs nothing. An image that is not on the host yet is pulled
    (or built) first, so the uid is read from the image ``up`` will run; when it
    still cannot be read, nothing is recreated.

    Docker refills an empty named volume from the image, and resets its root to
    the image's mount point, each time it creates a container that mounts it.
    So the app's containers are created first whenever one of them, or one of
    its volumes, does not exist yet (``create_app_volumes``). When a writable
    volume is still empty after the grant, the containers ``up`` would recreate
    (a changed definition or image) are recreated now, unstarted
    (``converge_app_containers``), so Docker fills or resets the volume before
    the grant runs again; that grant writes ``KEEP_NAME`` into each volume still
    empty, so no later create (a force-recreate, ``compose run``) undoes it, and
    no image content is held out of a volume Docker had not filled yet. ``up``
    then only starts them. App containers already looping on the refusal are
    restarted.
    """
    if config is None:
        config = launcher.compose_config_json() or {}
    kind, uid, gid, detail = fetch_app_image(launcher, config, image)
    if kind == "unknown":
        return False, (
            f"Could not read which user {image} runs as: it is not on this host and could not be "
            "pulled or built, so nothing was recreated."
            + (f"\n{detail[-1500:]}" if detail else "")
        )
    if kind == "root":
        return True, ""
    if kind == "named":
        return False, (
            f"{image} runs as a named user, so Composer cannot tell which uid needs access to "
            "the app's data. Use a numeric USER uid:gid in the Dockerfile (DjangoLux images use 10001:0)."
        )
    missing = missing_app_volumes(launcher, config)
    absent = missing_app_containers(launcher, config)
    if missing or absent:
        created, detail = create_app_volumes(launcher, config)
        if not created:
            what = ", ".join(missing) if missing else "the containers of " + ", ".join(absent)
            return False, (
                f"Could not create {what} for uid {uid} (gid {gid}) to be granted access "
                "before the first start, so nothing was started."
                + (f"\n{detail}" if detail else "")
            )
    try:
        scan = run(launcher, "scan", uid=uid, gid=gid)
        empty = any(item.get("empty") for item in scan["targets"])
        if not totals(scan)["wrong"] and not scan["missing"] and not empty:
            return True, ""
        summary = run(launcher, "apply", uid=uid, gid=gid) if totals(scan)["wrong"] or scan["missing"] else None
    except PermissionsError as exc:
        return False, f"Could not prepare the app's data for uid {uid} (gid {gid}): {exc}"
    if summary is not None and (totals(summary)["errors"] or not summary.get("ok", True)):
        return False, refusal(summary, uid, gid, "run ./start.sh again", outcome=", so nothing was recreated")
    changed = totals(summary)["changed"] if summary is not None else 0
    manifests = [summary["manifest"]] if summary is not None and summary.get("manifest") else []
    if empty:
        converged, detail = converge_app_containers(launcher, config)
        if not converged:
            return False, (
                f"Could not create the app's containers for uid {uid} (gid {gid}) before the grant, so nothing "
                "was started." + (f"\n{detail}" if detail else "")
            )
        try:
            summary = run(launcher, "apply", uid=uid, gid=gid, keep_empty=True)
        except PermissionsError as exc:
            return False, f"Could not prepare the app's data for uid {uid} (gid {gid}): {exc}"
        if totals(summary)["errors"] or not summary.get("ok", True):
            return False, refusal(
                summary, uid, gid, "run ./start.sh again",
                outcome=" (its containers were created but not started)",
            )
        changed += totals(summary)["changed"]
        if summary.get("manifest"):
            manifests.append(summary["manifest"])
    counts = dict(totals(summary), changed=changed)
    summary = dict(summary, manifest=", ".join(manifests))
    restarted = restart_refused(launcher, config) if counts["changed"] else []
    if not counts["changed"] and not counts["kept"] and not counts["hardlinks"]:
        return True, ""
    note = f"App data ready for uid {uid} (gid {gid})"
    if counts["changed"]:
        note += f": granted group access to {counts['changed']} entries (manifest {summary['manifest']})"
    if counts["kept"]:
        note += (
            f"; added {KEEP_NAME} to {counts['kept']} empty volume(s), so Docker does not reset their root "
            "when it creates a container"
        )
    if counts["hardlinks"]:
        note += f"; {counts['hardlinks']} multiply-linked file(s) left unchanged"
    if restarted:
        note += f"; restarted {', '.join(restarted)}, which had stopped on the refusal"
    return True, note + "."


def run_cli(argv: List[str]) -> int:
    """``composer app-permissions revert <manifest>``, and the sibling actions."""
    if "--spec" in argv:
        return run_sibling(argv)
    parser = argparse.ArgumentParser(
        prog="composer app-permissions",
        description="Undo a group-access grant from its manifest. To grant access, run 'composer check --fix'.",
    )
    parser.add_argument("action", choices=["revert"])
    parser.add_argument("manifest", help="app-permissions.tsv.gz written by a grant")
    parser.add_argument("-f", "--file", help="Compose file")
    parser.add_argument("-d", "--dev", action="store_true", help="Development compose files")
    args = parser.parse_args(argv)

    from .launcher import DockerComposeLauncher

    launcher = DockerComposeLauncher()
    launcher.compose_file = args.file
    launcher.dev_mode = args.dev
    launcher.resolve_active_compose_files()
    launcher.resolve_secrets()
    try:
        summary = run(launcher, "revert", revert_manifest=args.manifest)
    except PermissionsError as exc:
        print(f"✖ {exc}", file=sys.stderr)
        return 1
    counts = totals(summary)
    print(f"✔ Restored {counts['reverted']} entries; {counts['skipped']} changed since the grant and were left alone.")
    return 1 if counts["errors"] else 0


