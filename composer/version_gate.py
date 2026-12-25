import json
import os
import re
from typing import List, Optional, Tuple

from . import safe_files
from .service_selection import scoped_service_list

# Default image label carrying the release version. OCI-standard; override with
# COMPOSER_VERSION_LABEL for a project-specific label (e.g. a baked framework
# version).
DEFAULT_VERSION_LABEL = "org.opencontainers.image.version"
DEFAULT_ACTIVE_VERSION_KEY = "version"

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

# A DjangoLux deployment can answer what an older target image actually does to
# the release it is running. Opt-in: without the command the gate is unchanged.
DEFAULT_RUNTIME_GATE_SERVICE = "web"
RUNTIME_GATE_COMMAND = ["python", "manage.py", "dlux_image_gate"]


class VersionGateMixin:
    """Preflight guard for deploy update flows (``-u``).

    When wired up (``COMPOSER_ACTIVE_VERSION_FILE`` set), it refuses to recreate
    onto a target image whose version label is OLDER than the deployment's
    currently-active version — the one dangerous move a generic pull-and-restart
    can't undo, because forward-only migrations may already have run against the
    newer schema. Bypass with ``--force``.

    The gate is opt-in and generic: with no active-version source configured it
    is disabled and always passes. Once configured it fails closed: a target
    without a readable version label, or an active version it cannot establish,
    is refused too, since either may hide a downgrade. With no active-version
    file the active version is the running app image's label (what DjangoLux
    runs then); only a stack with no app container at all passes without one.
    ``--force`` is the deliberate override for every refusal.
    """

    def gate_enabled(self) -> bool:
        return bool(getattr(self, "active_version_file", None))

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

    def read_active_version(self) -> Optional[str]:
        """Read the deployment's active version from the configured JSON file
        and key (e.g. the dlux runtime ``active.json`` → ``version``)."""
        path = getattr(self, "active_version_file", None)
        if not path:
            return None
        try:
            payload = json.loads(safe_files.read_bounded(path))
        except (OSError, ValueError, RecursionError):
            return None
        key = getattr(self, "active_version_key", None) or DEFAULT_ACTIVE_VERSION_KEY
        value = payload
        for part in str(key).split("."):
            if not isinstance(value, dict) or part not in value:
                return None
            value = value[part]
        version = str(value).strip()
        return version or None

    def active_version_file_present(self) -> bool:
        path = getattr(self, "active_version_file", None)
        return bool(path) and os.path.lexists(path)

    def running_image_version(self) -> Optional[str]:
        """The version label of the image the app container runs right now.

        DjangoLux reads a missing ``active.json`` as "running the release baked
        into the current image", so that label is the active version then. The
        gate runs after the pull and before the recreate, and a container keeps
        the image id it was created from, so a tag the pull just moved does not
        change the answer. None when no container exists yet.
        """
        service = getattr(self, "runtime_gate_service", None) or DEFAULT_RUNTIME_GATE_SERVICE
        ok, out, _ = self.run_docker_compose(["ps", "--all", "-q", service], timeout=15)
        containers = [line.strip() for line in (out or "").splitlines() if line.strip()] if ok else []
        # A failed `ps` is not "nothing deployed": only a clean, empty answer is.
        self._gate_no_app_container = ok and not containers
        if not containers:
            return None
        ok, out, _ = self.run_command(
            ["docker", "inspect", "--format", "{{.Image}}", containers[0]], timeout=15
        )
        image_id = (out or "").strip() if ok else ""
        return self.image_label_version(image_id) if image_id else None

    def _has_app_container(self) -> bool:
        return not getattr(self, "_gate_no_app_container", False)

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

    def runtime_release_verdict(self, target_label: str) -> Optional[dict]:
        """Ask the deployment what an older target image does to its active release.

        The gate blocks a downgrade because old code against a forward-migrated
        schema cannot be undone. A DjangoLux deployment can answer that
        precisely: its active release lives on the runtime volume and is what
        actually runs, so an image baking an older version does not by itself
        downgrade anything.

        Best-effort. Any failure — no such command, service down, unparseable
        output — returns None and the caller blocks exactly as it does today, so
        a deployment without the command is unaffected.
        """
        service = (
            getattr(self, "runtime_gate_service", None) or DEFAULT_RUNTIME_GATE_SERVICE
        )
        ok, out, _ = self.run_docker_compose(
            ["exec", "-T", service]
            + RUNTIME_GATE_COMMAND
            + ["--baked-dlux-version", str(target_label or "")],
            timeout=30,
        )
        if not ok:
            return None
        text = out or ""
        # The command prints JSON; compose may prepend its own noise.
        start, end = text.find("{"), text.rfind("}")
        if start < 0 or end <= start:
            return None
        try:
            verdict = json.loads(text[start : end + 1])
        except ValueError:
            return None
        return verdict if isinstance(verdict, dict) else None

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
        from .watcher import _release_manifest_from_label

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
                 "--security-opt", "no-new-privileges:true", "--entrypoint", "python", image,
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

    def preflight_stack_gate(self) -> Tuple[bool, str]:
        """Stop a card or agent deploy of an image that needs newer stack files.

        A 1.15 app on a schema-4 stack (no ``worker``) took the 1.16 image from
        its Updates card: the 1.16 updater runs only in ``worker``, so nothing
        finished the update or lowered the maintenance flag.

        Refused only where the version gate is wired (``gate_enabled()``: the
        resident pair's image-update trigger and ``recovery_deploy``). A deploy
        from the host shell gets the same sentence as a deploy warning and
        proceeds: on an old stack the operator's way out is often to deploy the
        new image first and run ``check --fix`` after it, since the file steps
        need a newer running DjangoLux (E3b). ``agent update`` moves only the
        resident pair and is never gated. ``--force`` silences it.
        """
        message = self.stack_gate_finding() or self.composer_floor_finding()
        if not message:
            return True, ""
        if getattr(self, "force", False):
            return True, f"{message} --force was given — proceeding."
        if not self.gate_enabled() and getattr(self, "pre_check_mode", "off") != "off":
            # The check before the start judges it, after the repairs that may settle it.
            return True, ""
        if not self.gate_enabled():
            warnings = getattr(self, "deploy_warnings", None)
            if warnings is None:
                warnings = self.deploy_warnings = []
            warnings.append(message)
            return True, message
        return False, f"{message}\n   Re-run with --force to update anyway."

    def warn_stack_gate(self) -> None:
        """The stack gate of a plain ``./start.sh``, which pulls nothing: a warning, never a refusal.

        Runs after the downgrade guard, which fetched a missing app image to read
        its labels. Development and build runs are skipped as they are there: the
        image they start is built from the source.
        """
        if any(getattr(self, name, False) for name in ("dev_mode", "build_images", "force")):
            return
        if getattr(self, "pre_check_mode", "off") != "off":
            return
        for message in (self.stack_gate_finding(), self.composer_floor_finding()):
            if message:
                self.warn_operator(message)

    def composer_floor_finding(self) -> str:
        """The sentence for an app image whose DjangoLux needs a newer Composer than this one, or "".

        An inline update is refused below the same floor (``dlux_release_source``). An
        image that does not say needs nothing.
        """
        from .dlux_release_source import _version_at_least
        from .version import read_composer_version

        self.gate_composer_floor = None
        target = getattr(self, "app_image_target", None)
        if target is None or getattr(self, "pin_resident", None) is not None:
            return ""
        image, _services = target()
        if not image:
            return ""
        found = self.image_requirements(image)
        requires = str(found.get("composer") or "")
        mine = read_composer_version()
        if not requires or _version_at_least(mine, requires):
            return ""
        self.gate_composer_floor = {"image": image, "required": requires, "running": mine}
        return (
            f"Composer gate ('{image}'): its DjangoLux {found.get('version') or ''} requires Composer {requires}; this is "
            f"Composer {mine}. Run ./start.sh update self and ./start.sh agent update on the server first, then update."
        )

    def stack_gate_finding(self) -> str:
        """The sentence for an image that needs newer stack files than this deployment has, or "".

        An unstamped stack is unknown, not old, and gets none.
        """
        from .stack_schema import deployment_schema

        self.gate_stack_schema = None
        if getattr(self, "pin_resident", None) is not None:
            return ""
        deployed = deployment_schema(".")
        if not deployed:
            return ""
        for image in self.compose_config_images():
            needed = self.image_stack_schema(image)
            if not needed or needed <= deployed:
                continue
            self.gate_stack_schema = {"image": image, "required": needed, "deployed": deployed}
            return (
                f"Stack gate ('{image}'): This image needs stack schema {needed}; this "
                f"deployment's stack files are schema {deployed}. Run ./start.sh check --fix "
                f"on the server first, then update."
            )
        return ""

    def preflight_version_gate(self) -> Tuple[bool, str]:
        """Returns (ok, message). ``ok`` False means block the recreate.

        Records ``gate_active_version``/``gate_target_version``/``gate_images``
        for the status file. The stack gate runs first: it refuses where the
        version gate is configured and only warns elsewhere. Passes when the gate
        is disabled; a target image without a readable version label blocks
        unless ``--force`` is set.
        """
        stack_ok, stack_message = self.preflight_stack_gate()
        if not stack_ok:
            return False, stack_message
        if not self.gate_enabled():
            return True, ""

        active_raw = self.read_active_version()
        active_from = "file"
        if active_raw is None and not self.active_version_file_present():
            active_raw = self.running_image_version()
            active_from = "running image"
        self.gate_active_version = active_raw
        active = self.parse_version(active_raw)

        images = self.compose_config_images()
        self.gate_images = images

        target_versions: List[Tuple[Tuple[int, ...], str, str]] = []
        for image in images:
            label = self.image_label_version(image)
            parsed = self.parse_version(label)
            if parsed is not None:
                target_versions.append((parsed, label, image))

        if not target_versions:
            self.gate_target_version = None
            label = getattr(self, "version_label", None) or DEFAULT_VERSION_LABEL
            named = ", ".join(f"'{image}'" for image in images) or "(none resolved)"
            if getattr(self, "force", False):
                return True, (
                    f"Version gate: no target image carries a readable '{label}' label, "
                    f"but --force was given — proceeding without a version check."
                )
            return False, (
                f"Version gate: no target image carries a readable '{label}' label "
                f"(checked {named}), so Composer cannot tell whether this update is a "
                f"downgrade of the active version {active_raw or 'unknown'}.\n"
                f"   Rebuild the image with that label, or re-run with --force to "
                f"update without the version check."
            )

        # Report the lowest target version (the one that could regress).
        lowest = min(target_versions, key=lambda item: item[0])
        self.gate_target_version = lowest[1]

        if active is None:
            if active_from == "running image" and active_raw is None and not self._has_app_container():
                return True, (
                    "Version gate: nothing is deployed yet (no active.json and no app "
                    "container), so there is no version to downgrade."
                )
            if getattr(self, "force", False):
                return True, (
                    "Version gate: could not read the active version, but --force was "
                    "given — proceeding without a version check."
                )
            where = (
                f"{getattr(self, 'active_version_file', '')} is unreadable"
                if active_from == "file"
                else "there is no active.json and the running app image has no readable version label"
            )
            return False, (
                f"Version gate: {where}, so Composer cannot tell whether "
                f"{lowest[1]} ('{lowest[2]}') is a downgrade.\n"
                f"   Re-run with --force to update without the version check."
            )

        if self._version_lt(lowest[0], active):
            if getattr(self, "force", False):
                return True, (
                    f"Version gate: {lowest[1]} < active {active_raw}, but --force was "
                    f"given — proceeding."
                )
            verdict = self.runtime_release_verdict(lowest[1]) or {}
            self.gate_runtime_verdict = verdict.get("verdict") or None
            detail = str(verdict.get("reason") or "").strip()
            if self.gate_runtime_verdict == "keep":
                # Not a downgrade: the deployment keeps running its own newer
                # release off the runtime volume, whatever the image bakes.
                return True, (
                    f"Version gate: target image '{lowest[2]}' bakes {lowest[1]}, older "
                    f"than the active {active_raw}, but the deployment keeps its active "
                    f"release — proceeding."
                    + (f"\n   {detail}" if detail else "")
                )
            of = " (from the running app image)" if active_from == "running image" else ""
            message = (
                f"Version gate: target image '{lowest[2]}' is version {lowest[1]}, "
                f"OLDER than the active deployment version {active_raw}{of}. Recreating "
                f"onto it risks running old code against a forward-migrated schema.\n"
                f"   Re-run with --force to override."
            )
            if detail:
                message = f"{message}\n   {detail}"
            return False, message

        return True, ""
