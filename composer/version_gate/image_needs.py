"""What a target image says about itself: its version label, and the stack schema and Composer its DjangoLux needs."""

import json
import re
from typing import List, Optional, Tuple

from ..container_names import container_flags
from ..service_selection import scoped_service_list

# Default image label carrying the release version. OCI-standard; override with
# COMPOSER_VERSION_LABEL for a project-specific label (e.g. a baked framework
# version).
DEFAULT_VERSION_LABEL = "org.opencontainers.image.version"

_GO_NO_VALUE = "<no value>"

# What a DjangoLux application image needs from the stack files: the schema its
# project files were written for, or the floor of the DjangoLux it bakes when
# the image predates the label. Same table as DjangoLux's
# dlux.contracts.stack.STACK_SCHEMA_FLOORS: (first release, schema it needs).
STACK_SCHEMA_LABEL = "org.dlux.stack-schema"
PROJECT_MANIFEST_LABEL = "org.dlux.project.release-manifest"
STACK_SCHEMA_FLOORS = (((1, 16, 0), 5),)

# What the DjangoLux in an application image requires, from the release manifest inside
# its package. An image without DjangoLux prints an empty object.
IMAGE_REQUIREMENTS_SCRIPT = "\n".join((
    "import importlib.util, json, pathlib",
    "found = {}",
    "spec = importlib.util.find_spec('dlux')",
    "if spec and spec.origin:",
    "    try:",
    "        manifest = json.loads(pathlib.Path(spec.origin).with_name('release-manifest.json').read_text('utf-8'))",
    "        requires = manifest.get('requires') or {}",
    "        found = {'version': manifest.get('version'), 'stack_schema': requires.get('stack_schema'),",
    "                 'composer': (requires.get('services') or {}).get('composer')}",
    "    except (OSError, ValueError, AttributeError):",
    "        pass",
    "print(json.dumps(found))",
))


class ImageNeedsMixin:
    """Reads versions and requirements from the images in scope."""

    @staticmethod
    def parse_version(raw) -> Optional[Tuple[int, ...]]:
        """Lightweight PEP440/semver-ish parse into a comparable int tuple.
        Returns None when no numeric release component is present. Avoids a
        dependency on ``packaging`` (not installed in the composer image)."""
        text = str(raw or "").strip()
        # Take the leading release segment (digits and dots), before any
        # pre/post/dev suffix or build metadata.
        m = re.match(r"\s*v?(\d+(?:\.\d+)*)", text)
        if not m:
            return None
        return tuple(int(part) for part in m.group(1).split("."))

    @classmethod
    def _version_lt(cls, a: Tuple[int, ...], b: Tuple[int, ...]) -> bool:
        width = max(len(a), len(b))
        a = a + (0,) * (width - len(a))
        b = b + (0,) * (width - len(b))
        return a < b

    def compose_config_images(self) -> List[str]:
        """Resolved image refs for the services in scope for this update."""
        args = ["config", "--images"]
        scoped = scoped_service_list(getattr(self, "pull_service", None))
        if scoped:
            args.extend(scoped)
        elif getattr(self, "exclude_services", None):
            if not getattr(self, "services", None):
                if not self.discover_services(silent=True):
                    return []
            services = getattr(self, "services", []) or []
            if not services:
                return []
            args.extend(services)
        ok, out, _ = self.run_docker_compose(args, timeout=15)
        if not ok:
            return []
        seen: List[str] = []
        for line in out.splitlines():
            ref = line.strip()
            if ref and ref not in seen:
                seen.append(ref)
        return seen

    def image_label_version(self, image: str) -> Optional[str]:
        label = getattr(self, "version_label", None) or DEFAULT_VERSION_LABEL
        ok, out, _ = self.run_command(
            [
                "docker", "image", "inspect", image,
                "--format", f'{{{{ index .Config.Labels "{label}" }}}}',
            ],
            timeout=15,
        )
        if not ok:
            return None
        value = out.strip()
        if not value or value == _GO_NO_VALUE:
            return None
        return value

    def image_stack_schema(self, image: str) -> Optional[int]:
        """The stack schema an application image needs, or None when nothing says.

        What the DjangoLux inside it requires, when it says so: its label names the
        schema its project files were written for, and DjangoLux 1.19 in an image
        labelled 6 runs on a schema 5 stack. Otherwise the higher of that
        ``org.dlux.stack-schema`` label and the floor of the DjangoLux its project
        release manifest says it bakes. Images that carry neither (the database, the
        cache) need nothing and are not asked.
        """
        # DowngradeGuardMixin.image_labels, which every deploy already has.
        reader = getattr(self, "image_labels", None)
        labels = (reader(image) if reader else None) or {}
        needs = []
        raw = str(labels.get(STACK_SCHEMA_LABEL) or "").strip()
        if raw.isdigit() and int(raw) > 0:
            needs.append(int(raw))
        from ..watcher import _release_manifest_from_label

        manifest = _release_manifest_from_label(labels.get(PROJECT_MANIFEST_LABEL)) or {}
        baked = self.parse_version(manifest.get("baked_dlux_version"))
        if baked is not None:
            needs.extend(
                schema for first, schema in STACK_SCHEMA_FLOORS
                if not self._version_lt(baked, first)
            )
        if not needs:
            return None
        stated = re.fullmatch(r"\s*(?:>=)?\s*(\d+)\s*", str(self.image_requirements(image).get("stack_schema") or ""))
        return int(stated.group(1)) if stated else max(needs)

    def image_requirements(self, image: str) -> dict:
        """``{"version", "stack_schema", "composer"}`` of the DjangoLux in a local image, or {}.

        Read in a throwaway container without network or mounts, once per run.
        """
        cache = self.__dict__.setdefault("_image_requirements_cache", {})
        if getattr(self, "run_command", None) is None:
            return cache.get(image, {})
        if image not in cache:
            ok, out, _ = self.run_command(
                ["docker", "run", "--rm", "--pull", "never", "--network", "none", "--cap-drop", "ALL",
                 "--security-opt", "no-new-privileges:true", *container_flags("image-check"), "--entrypoint", "python", image,
                 "-c", IMAGE_REQUIREMENTS_SCRIPT],
                timeout=60,
            )
            lines = [line.strip() for line in (out or "").splitlines() if line.strip()] if ok else []
            try:
                found = json.loads(lines[-1]) if lines else {}
            except ValueError:
                found = {}
            cache[image] = found if isinstance(found, dict) else {}
        return cache[image]
