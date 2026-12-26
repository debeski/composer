"""The DjangoLux runtime volume, read and written in a throwaway Composer container: the active release, its image floor, and the second copy of the deploy record."""

import json
from typing import Dict, Mapping, Optional

from .. import dlux_key_env
from ..container_names import container_flags
from .deploy_record import DATABASE_KEY, record_database
from .release_versions import DIMENSIONS

RUNTIME_ROOT = "/opt/dlux-runtime"
RUNTIME_RECORD = "state/composer-deployed.json"

# Runs in a throwaway Composer container. Prints {"active", "floor"} for the
# active volume release (none while the image release is in force) and
# {"record"} for the downgrade record kept on the volume. "update" is what an update left
# there: how long the maintenance flag is up, whether a request waits for its answer, how long
# nothing has happened, and the newest DjangoLux release composer-agent reported.
RUNTIME_STATE_SCRIPT = """
import json, os, stat, sys, time
root = os.open(sys.argv[1] if len(sys.argv) > 1 else "/opt/dlux-runtime", os.O_RDONLY | os.O_DIRECTORY)
out = {}
# Other services write the volume: no link is followed, nothing but a regular file is read, and never more than 1 MiB.
def folder(*names):
    opened = os.dup(root)
    for name in names:
        above = opened
        try:
            opened = os.open(name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=above)
        finally:
            os.close(above)
    return opened
def names_in(kind):
    inside = folder(kind)
    try:
        return sorted(os.listdir(inside))
    finally:
        os.close(inside)
def read(*names):
    inside = folder(*names[:-1])
    try:
        entry = os.open(names[-1], os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=inside)
    finally:
        os.close(inside)
    if not stat.S_ISREG(os.fstat(entry).st_mode):
        os.close(entry)
        raise OSError("not a regular file")
    with os.fdopen(entry, "rb") as stream:
        return json.loads(stream.read(1048576).decode("utf-8"))
try:
    record = read("state", "composer-deployed.json")
    if isinstance(record, dict):
        out["record"] = {key: str(record[key]) for key in ("app", "dlux") if record.get(key)}
        out["record_image"] = {key: str(record[key]) for key in ("image", "image_id") if record.get(key)}
        if isinstance(record.get("database"), dict):
            out["record_database"] = {key: str(value) for key, value in record["database"].items()}
except Exception:
    pass
try:
    active = read("state", "active.json")
    version = str(active.get("version") or "").strip()
    if active.get("source") == "volume" and version and "/" not in version and version not in (".", ".."):
        out["active"] = version
        manifest = read("releases", version, "dlux", "release-manifest.json")
        requires = manifest.get("requires") or {}
        floor = str(requires.get("baked_image") or manifest.get("image_baseline") or "")
        out["floor"] = floor.strip().lstrip(">=").strip()
except Exception:
    pass
try:
    out["secrets_key"] = read("state", "secrets-key.json")
except Exception:
    pass
def age(*names):
    inside = folder(*names[:-1])
    try:
        info = os.stat(names[-1], dir_fd=inside, follow_symlinks=False)
    finally:
        os.close(inside)
    if not stat.S_ISREG(info.st_mode):
        raise OSError("not a regular file")
    passed = int(time.time() - info.st_mtime)
    return max(0, passed) if passed > -60 else -1  # -1: the clock was set back since
update, quiet = {}, []
for request in ("image-update-request.json", "package-update-request.json"):
    try:
        token = str(read("state", request).get("token") or "")
    except Exception:
        continue
    try:
        answered = str(read("state", request + ".ack").get("token") or "")
        quiet.append(age("state", request + ".ack"))
    except Exception:
        answered = ""
    if token and token != answered:
        try:
            update["waiting"] = min(update.get("waiting", 10 ** 9), age("state", request))
        except Exception:
            pass
try:
    update["flag"] = age("state", "maintenance")
    quiet.append(update["flag"])
    quiet.append(age("state", "deploy-status.json"))
except Exception:
    pass
quiet = [seconds for seconds in quiet if seconds >= 0]
if quiet:
    update["quiet"] = min(quiet)
try:
    newest = str(read("state", "package-available.json").get("version") or "")[:40]
    if newest:
        update["newest"] = newest
except Exception:
    pass
if update:
    out["update"] = update
manifests = {}
# An update that was rolled back by itself is moved to failed/, and its migrations stay in the database.
for kind in ("releases", "failed"):
    try:
        found = names_in(kind)
    except Exception:
        continue
    for release in found:
        if release.startswith("."):
            continue
        try:
            manifest = read(kind, release, "dlux", "release-manifest.json")
        except Exception:
            continue
        if isinstance(manifest, dict):
            migrations = manifest.get("migrations")
            compatible = migrations.get("rollback_compatible") if isinstance(migrations, dict) else None
            manifests[kind + "/" + release] = {
                "version": str(manifest.get("version") or release),
                "rollback_compatible": compatible if isinstance(compatible, bool) else None,
            }
if manifests:
    out["manifests"] = manifests
print(json.dumps(out))
"""

# Runs in a throwaway Composer container: writes argv[2] (JSON) as the volume's
# downgrade record, atomically and group-writable like every runtime writer.
RUNTIME_WRITE_SCRIPT = """
import os, sys, uuid
name, temporary = "composer-deployed.json", ".composer-deployed.json." + uuid.uuid4().hex + ".tmp"
os.makedirs(sys.argv[1], exist_ok=True)
root = os.open(sys.argv[1], os.O_RDONLY | os.O_DIRECTORY)
try:
    os.mkdir("state", dir_fd=root)
except FileExistsError:
    pass
state = os.open("state", os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=root)
entry = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o664, dir_fd=state)
try:
    with os.fdopen(entry, "w", encoding="utf-8") as stream:
        os.fchmod(stream.fileno(), 0o664)
        stream.write(sys.argv[2] + "\\n")
    os.rename(temporary, name, src_dir_fd=state, dst_dir_fd=state)
except BaseException:
    os.unlink(temporary, dir_fd=state)
    raise
"""


class RuntimeVolumeMixin:
    """Reads and writes the DjangoLux runtime volume."""

    def runtime_volume(self) -> str:
        """The stack's existing DjangoLux runtime volume, or "" (never created here)."""
        from ..dlux_runtime_access import find_runtime_volume, qualified_volume_name

        config = self.compose_config_json() or {}
        short_name = find_runtime_volume(config, RUNTIME_ROOT)
        if not short_name:
            return ""
        volume = qualified_volume_name(config, short_name)
        # `docker run -v` would create a missing volume: use only one that exists.
        ok, _, _ = self.run_command(["docker", "volume", "inspect", volume], timeout=20)
        return volume if ok else ""

    def run_in_runtime_volume(self, volume: str, script: str, *args: str, write: bool = False):
        """Run ``script`` in a throwaway Composer container with the volume mounted."""
        from ..dlux_runtime_access import self_image

        mount = f"{volume}:{RUNTIME_ROOT}" + ("" if write else ":ro")
        return self.run_command(
            [
                "docker", "run", "--rm", "--pull", "never", "--network", "none",
                "-v", mount, *container_flags("runtime-volume"), "--entrypoint", "python",
                self_image(self.run_command), "-c", script, RUNTIME_ROOT, *args,
            ],
            timeout=60,
        )

    def runtime_state(self, volume: str) -> Dict[str, object]:
        """``{"active", "floor", "record"}`` read from the runtime volume, or {}."""
        if not volume:
            return {}
        ok, out, _ = self.run_in_runtime_volume(volume, RUNTIME_STATE_SCRIPT)
        if not ok:
            return {}
        lines = (out or "").strip().splitlines()
        try:
            payload = json.loads(lines[-1]) if lines else {}
        except ValueError:
            return {}
        if not isinstance(payload, dict):
            return {}
        state: Dict[str, object] = {
            key: str(payload[key]) for key in ("active", "floor") if payload.get(key)
        }
        record = payload.get("record")
        if isinstance(record, dict):
            state["record"] = {key: str(record[key]) for key, _ in DIMENSIONS if record.get(key)}
            state["record_database"] = record_database({DATABASE_KEY: payload.get("record_database")})
            if isinstance(payload.get("record_image"), dict):
                state["record_image"] = {key: str(value) for key, value in payload["record_image"].items()}
        update = payload.get("update")
        if isinstance(update, dict):
            state["update"] = {
                **{key: update[key] for key in ("flag", "waiting", "quiet") if type(update.get(key)) is int},
                "newest": str(update.get("newest") or ""),
            }
        secrets_key = dlux_key_env.read_state(payload.get("secrets_key"))
        if secrets_key:
            state["secrets_key"] = secrets_key
        manifests = payload.get("manifests")
        if isinstance(manifests, dict):
            state["manifests"] = {
                str(name): {"version": str(entry.get("version") or name),
                            "rollback_compatible": entry.get("rollback_compatible")}
                for name, entry in manifests.items() if isinstance(entry, dict)
            }
        return state

    def write_runtime_record(self, volume: str, payload: Mapping[str, str]) -> Optional[str]:
        """Write the downgrade record to the runtime volume; why it failed, or None."""
        ok, out, err = self.run_in_runtime_volume(
            volume, RUNTIME_WRITE_SCRIPT, json.dumps(dict(payload), indent=2), write=True
        )
        if ok:
            return None
        detail = (err or out or "").strip().splitlines()
        return detail[-1][:200] if detail else "the write container failed"
