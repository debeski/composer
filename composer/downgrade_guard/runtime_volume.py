"""The DjangoLux runtime volume, read and written in a throwaway Composer container: the active release, its image floor, and the second copy of the deploy record."""

import json
from typing import Dict, Mapping, Optional

from .. import dlux_key_env
from .deploy_record import DATABASE_KEY, record_database
from .release_versions import DIMENSIONS

RUNTIME_ROOT = "/opt/dlux-runtime"
RUNTIME_RECORD = "state/composer-deployed.json"

# Runs in a throwaway Composer container. Prints {"active", "floor"} for the
# active volume release (none while the image release is in force) and
# {"record"} for the downgrade record kept on the volume.
RUNTIME_STATE_SCRIPT = """
import json, pathlib, sys
root = pathlib.Path(sys.argv[1] if len(sys.argv) > 1 else "/opt/dlux-runtime")
out = {}
try:
    record = json.loads((root / "state" / "composer-deployed.json").read_text(encoding="utf-8"))
    if isinstance(record, dict):
        out["record"] = {key: str(record[key]) for key in ("app", "dlux") if record.get(key)}
        out["record_image"] = {key: str(record[key]) for key in ("image", "image_id") if record.get(key)}
        if isinstance(record.get("database"), dict):
            out["record_database"] = {key: str(value) for key, value in record["database"].items()}
except Exception:
    pass
try:
    active = json.loads((root / "state" / "active.json").read_text(encoding="utf-8"))
    version = str(active.get("version") or "").strip()
    if active.get("source") == "volume" and version and "/" not in version and version not in (".", ".."):
        out["active"] = version
        manifest = json.loads((root / "releases" / version / "dlux" / "release-manifest.json").read_text(encoding="utf-8"))
        requires = manifest.get("requires") or {}
        floor = str(requires.get("baked_image") or manifest.get("image_baseline") or "")
        out["floor"] = floor.strip().lstrip(">=").strip()
except Exception:
    pass
try:
    out["secrets_key"] = json.loads((root / "state" / "secrets-key.json").read_text(encoding="utf-8"))
except Exception:
    pass
manifests = {}
# An update that was rolled back by itself is moved to failed/, and its migrations stay in the database.
for folder in ("releases", "failed"):
    try:
        found = sorted((root / folder).iterdir())
    except Exception:
        continue
    for release in found:
        if release.name.startswith("."):
            continue
        try:
            manifest = json.loads((release / "dlux" / "release-manifest.json").read_text(encoding="utf-8"))
        except Exception:
            continue
        if isinstance(manifest, dict):
            compatible = (manifest.get("migrations") or {}).get("rollback_compatible")
            manifests[folder + "/" + release.name] = {
                "version": str(manifest.get("version") or release.name),
                "rollback_compatible": compatible if isinstance(compatible, bool) else None,
            }
if manifests:
    out["manifests"] = manifests
print(json.dumps(out))
"""

# Runs in a throwaway Composer container: writes argv[2] (JSON) as the volume's
# downgrade record, atomically and group-writable like every runtime writer.
RUNTIME_WRITE_SCRIPT = """
import os, pathlib, sys, tempfile
path = pathlib.Path(sys.argv[1]) / "state" / "composer-deployed.json"
path.parent.mkdir(parents=True, exist_ok=True)
descriptor, temporary = tempfile.mkstemp(dir=path.parent, prefix="." + path.name + ".", suffix=".tmp")
try:
    with os.fdopen(descriptor, "w", encoding="utf-8") as stream:
        os.fchmod(stream.fileno(), 0o664)
        stream.write(sys.argv[2] + "\\n")
    os.replace(temporary, path)
except BaseException:
    os.unlink(temporary)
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
                "-v", mount, "--entrypoint", "python",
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
