"""The migrations an app image or a DjangoLux release ships, listed in a throwaway container without importing any of its code."""

import json
from typing import Dict, List, Mapping, Optional, Tuple

from .. import versions
from ..container_names import container_flags
from .runtime_volume import RUNTIME_ROOT

# Runs in a throwaway container of an app image (``--network none``, read-only):
# lists the Django migrations on disk, without importing Django or the project.
# Each root is one group: the image's working directory and PYTHONPATH (the
# project), its site-packages, and every extra argument (a DjangoLux release on
# the runtime volume). ``--only`` scans the arguments alone. A group's ``known``
# maps an app label (the directory holding ``migrations/``) to the migration
# names it ships, the ones a squashed migration ``replaces`` included; its
# ``manifest`` is the DjangoLux release manifest found in it.
MIGRATIONS_SCRIPT = r"""
import ast, json, os, site, stat, sys, sysconfig
SKIP = {"__pycache__", "node_modules", ".git", "static", "staticfiles", "media", "locale", "templates"}
args = sys.argv[1:]
only = bool(args) and args[0] == "--only"
extra = args[1:] if only else args
packages = []
for path in [sysconfig.get_paths().get("purelib"), sysconfig.get_paths().get("platlib")] + list(getattr(site, "getsitepackages", lambda: [])()):
    if path and os.path.isdir(path) and os.path.realpath(path) not in packages:
        packages.append(os.path.realpath(path))
roots = []
if not only:
    for path in [os.getcwd()] + [p for p in os.environ.get("PYTHONPATH", "").split(os.pathsep) if p]:
        if os.path.isdir(path):
            roots.append((os.path.realpath(path), "project"))
    roots += [(path, "package") for path in packages]
roots += [(os.path.realpath(path), "package") for path in extra if os.path.isdir(path)]
def read(path):
    # A release lies on a volume other services write: a pipe there is never waited for.
    entry = os.open(path, os.O_RDONLY | os.O_NONBLOCK)
    with os.fdopen(entry, "rb") as stream:
        info = os.fstat(entry)
        if not stat.S_ISREG(info.st_mode) or info.st_size > 512 * 1024:
            raise OSError("not read")
        return stream.read(512 * 1024).decode("utf-8", "replace")
def replaced(path):
    try:
        text = read(path)
        if "replaces" not in text:
            return []
        for node in ast.walk(ast.parse(text)):
            if isinstance(node, ast.Assign) and any(getattr(t, "id", "") == "replaces" for t in node.targets):
                return [tuple(map(str, pair)) for pair in ast.literal_eval(node.value) if len(pair) == 2]
    except Exception:
        return []
    return []
def manifest_in(root):
    for candidate in (os.path.join(root, "dlux", "release-manifest.json"),):
        try:
            data = json.loads(read(candidate))
        except Exception:
            continue
        if isinstance(data, dict):
            migrations = data.get("migrations")
            compatible = migrations.get("rollback_compatible") if isinstance(migrations, dict) else None
            return {"version": str(data.get("version") or ""),
                    "rollback_compatible": compatible if isinstance(compatible, bool) else None}
    return None
groups, seen = [], set()
for root, kind in roots:
    if root in seen:
        continue
    seen.add(root)
    nested = [other for other, _ in roots if other != root and other.startswith(root + os.sep)]
    known = {}
    for directory, dirs, files in os.walk(root):
        dirs[:] = [d for d in dirs if d not in SKIP and not d.startswith(".") and os.path.join(directory, d) not in nested]
        if os.path.basename(directory) != "migrations" or "__init__.py" not in files:
            continue
        label = os.path.basename(os.path.dirname(directory))
        names = known.setdefault(label, set())
        for name in files:
            if name.endswith(".py") and not name.startswith(("_", "~")):
                names.add(name[:-3])
                for app, old in replaced(os.path.join(directory, name)):
                    known.setdefault(app, set()).add(old)
    groups.append({"root": root, "kind": kind, "known": {k: sorted(v) for k, v in known.items()},
                   "manifest": manifest_in(root)})
print(json.dumps({"groups": groups}))
"""


def parse_scan(output: str) -> List[Dict[str, object]]:
    """The groups ``MIGRATIONS_SCRIPT`` printed, or [] when its output is not that."""
    lines = (output or "").strip().splitlines()
    try:
        payload = json.loads(lines[-1]) if lines else {}
    except ValueError:
        return []
    groups = payload.get("groups") if isinstance(payload, dict) else None
    result = []
    for group in groups if isinstance(groups, list) else []:
        if not isinstance(group, dict) or not isinstance(group.get("known"), dict):
            continue
        result.append({
            "root": str(group.get("root") or ""),
            "kind": "project" if group.get("kind") == "project" else "package",
            "known": {str(label): set(map(str, names)) for label, names in group["known"].items()
                      if isinstance(names, list)},
            "manifest": group.get("manifest") if isinstance(group.get("manifest"), dict) else None,
        })
    return result


def merged_known(groups) -> Tuple[Dict[str, set], set]:
    """``(known, project_labels)``: every migration the groups ship, and the labels of the project's own apps."""
    known: Dict[str, set] = {}
    project = set()
    for group in groups:
        for label, names in group["known"].items():
            known.setdefault(label, set()).update(names)
            if group["kind"] == "project":
                project.add(label)
    return known, project


def unknown_migrations(applied, known: Mapping[str, set]) -> List[Tuple[str, str]]:
    """Applied migrations of an app the code ships whose name it does not know.

    An app the code does not ship at all (removed since, or one a newer release
    added) is not compared: its rows prove nothing about the apps that run.
    """
    return sorted((app, name) for app, name in applied if app in known and name not in known[app])


def group_manifest(groups) -> Dict[str, object]:
    """The DjangoLux release manifest summary among ``groups``, or {}."""
    for group in groups:
        manifest = group.get("manifest")
        if isinstance(manifest, dict) and versions.try_parse(manifest.get("version")) is not None:
            return dict(manifest)
    return {}


class ShippedMigrationsMixin:
    """Lists the migrations an image ships."""

    def scan_migrations(self, image: str, extra: Tuple[str, ...] = (), volume: str = "",
                        only: bool = False) -> Optional[List[Dict[str, object]]]:
        """The migration groups ``image`` ships (``MIGRATIONS_SCRIPT``), or None when it cannot be listed."""
        argv = [
            "docker", "run", "--rm", "--pull", "never", "--network", "none", "--read-only",
            "-e", "PYTHONDONTWRITEBYTECODE=1",
        ]
        if volume:
            argv += ["-v", f"{volume}:{RUNTIME_ROOT}:ro"]
        argv += [*container_flags("migrations-check"), "--entrypoint", "python", image, "-I", "-c", MIGRATIONS_SCRIPT]
        argv += (["--only"] if only else []) + list(extra)
        ok, out, _ = self.run_command(argv, timeout=120)
        if not ok:
            return None
        groups = parse_scan(out)
        return groups if groups or (out or "").strip().endswith("}") else None

    def target_migrations(self, image: str, runtime: Mapping[str, object]):
        """What the target runs knows: its image, plus the active release on the runtime volume."""
        active = str(runtime.get("active") or "")
        volume = getattr(self, "guard_volume", "") or ""
        if active and volume:
            return self.scan_migrations(image, (f"{RUNTIME_ROOT}/releases/{active}",), volume)
        return self.scan_migrations(image)
