"""The part that runs inside the short-lived sibling container: walk each mount, report or grant or revert, and record every change in the manifest."""

from __future__ import annotations

import argparse
import errno
import gzip
import json
import os
import stat
from typing import Dict, Iterator, List, Optional, Tuple

from ..volume_files import open_folder, opened_folder
from .access_rule import _describe, needs, planned, SHARED_FILE_MODE

SIBLING_MANIFEST = "/composer-manifest"
QUICK_DEPTH = 2
SAMPLE_LIMIT = 20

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
