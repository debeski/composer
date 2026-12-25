"""Keeps a deploy from moving composer-agent and composer-executor by accident: a pair on a moving tag, or on an older Composer than the one that runs, is left out and the run says so."""

import os
from typing import Dict, List, Optional, Tuple


class ResidentHoldMixin:
    """Leaves the resident pair out of a run that would move it backwards."""

    def _resident_on_moving_tag(self, named=None) -> Tuple[List[str], Dict[str, str]]:
        """``(services, images)``: the resident services in scope whose block names no digest."""
        from ..stack_lifecycle import RESIDENT_SERVICES, images

        excluded = set(self.exclude_services or [])
        candidates = [
            name for name in RESIDENT_SERVICES
            if name not in excluded and (not named or name in named)
        ]
        if not candidates:
            return [], {}
        defined = images(self.compose_config_json())
        return [name for name in candidates if name in defined and "@sha256:" not in defined[name]], defined

    def _leave_out(self, held: List[str], warning: str) -> None:
        """Drop ``held`` from this run's services and say why in the deploy warnings."""
        self.exclude_services = list(self.exclude_services or []) + held
        self.services = [name for name in (self.services or []) if name not in held]
        for name in held:
            self.service_state.pop(name, None)
        warnings = getattr(self, "deploy_warnings", None)
        if warnings is None:
            warnings = self.deploy_warnings = []
        warnings.append(warning)

    def hold_unpinned_resident_pair(self) -> Optional[List[str]]:
        """Leave a resident pair on a moving tag out of a plain `update` or `pull`.

        The pair moves only through its pin (`agent update`, `update self`,
        `check --beta|--stable`). Pulling the channel tag its block names can move
        it backwards, so while the block names no digest the pair joins
        ``exclude_services`` and leaves a named scope. Returns the services held,
        or None when they were all the services named.
        """
        from ..service_selection import scoped_service_list
        from ..stack_lifecycle import join

        named = scoped_service_list(self.pull_service) or scoped_service_list(self.up_service)
        held, defined = self._resident_on_moving_tag(named)
        if not held:
            return []
        if named:
            rest = [name for name in named if name not in held]
            if not rest:
                self.exclude_services = list(self.exclude_services or []) + held
                return None
            if scoped_service_list(self.pull_service):
                self.pull_service = rest
            if scoped_service_list(self.up_service):
                self.up_service = rest
        one = len(held) == 1
        self._leave_out(held, (
            f"{join(held)} run{'s' if one else ''} {defined[held[0]]}, a moving tag, so this update left "
            f"{'it' if one else 'them'} as {'it was' if one else 'they were'}: the resident pair moves only "
            "through './start.sh agent update', which pins the channel's signed release."
        ))
        return held

    def _local_image_id(self, image: str) -> str:
        ok, out, _ = self.run_command(["docker", "image", "inspect", "--format", "{{.Id}}", image], timeout=15)
        return out.strip() if ok else ""

    def _composer_image_version(self, image: str) -> str:
        """The Composer release a local image carries: its manifest label, else its /app/VERSION."""
        import json

        from ..version import RELEASE_MANIFEST_LABEL

        try:
            manifest = json.loads((self.image_labels(image) or {}).get(RELEASE_MANIFEST_LABEL) or "{}")
        except ValueError:
            manifest = {}
        version = str(manifest.get("version") or "").strip() if isinstance(manifest, dict) else ""
        if version:
            return version
        ok, out, _ = self.run_command(
            ["docker", "run", "--rm", "--network", "none", "--entrypoint", "cat", image, "/app/VERSION"],
            timeout=30,
        )
        return out.strip() if ok else ""

    def hold_older_resident_tag(self) -> List[str]:
        """Keep an unscoped `up` from recreating the pair on an older Composer.

        The block can come to name an older Composer than the running pair in two
        ways: the wrapper pulled the channel tag before the first pin (a new image
        ID behind the same reference), or the pinned block itself names an older
        release (a ``compose.yml`` restored from git or a backup, an edited pin
        line: R2-023). Either way `up` would recreate the pair backwards. A
        running resident whose block names an older release, an image whose
        release cannot be read, or a pinned image whose version is not the one
        its tag names (R2-025) is left out of `up`. A newer or equal release, a
        stopped pair and an explicit ``COMPOSER_SELF_IMAGE`` go ahead as before.
        Returns the services held.
        """
        from .. import image_pin
        from ..service_selection import scoped_service_list
        from ..stack_lifecycle import RESIDENT_SERVICES, images, join
        from ..versions import try_parse

        if os.environ.get("COMPOSER_SELF_IMAGE", "").strip() or scoped_service_list(self.up_service):
            return []
        excluded = set(self.exclude_services or [])
        defined = images(self.compose_config_json())
        candidates = [name for name in RESIDENT_SERVICES if name not in excluded and name in defined]
        if not candidates:
            return []
        ok, rows, _ = self.get_compose_ps_entries()
        containers = {
            str(row.get("Service") or ""): str(row.get("ID") or "")
            for row in (rows if ok else [])
            if str(row.get("State") or "").lower() == "running" and row.get("ID")
        }
        held, seen = [], {}
        detail = ""
        running_versions = []
        for name in candidates:
            if not containers.get(name):
                continue
            found, out, _ = self.run_command(
                ["docker", "inspect", "--format", "{{.Image}}", containers[name]], timeout=15)
            running = out.strip() if found else ""
            reference = defined[name]
            tagged = self._local_image_id(reference)
            pin = image_pin.parse_ref(reference)
            if running and running == tagged and pin is not None:
                seen.setdefault(running, self._composer_image_version(running))
                if try_parse(seen[running]) not in (None, try_parse(pin.version)):
                    self.warn_operator(
                        f"{name} runs {reference}, whose tag names Composer {pin.version}, but that image is "
                        f"Composer {seen[running]}: the lock or the block pins a digest of another release. Run "
                        "'./start.sh agent update' to pin the channel's verified release."
                    )
            if not running or running == tagged:
                continue
            for image in (running, tagged):
                if image and image not in seen:
                    seen[image] = self._composer_image_version(image)
            actual = seen.get(tagged, "") if tagged else ""
            mine = try_parse(seen.get(running))
            running_versions.append(seen.get(running) or "")
            if pin is not None and actual and try_parse(actual) is not None and \
                    try_parse(actual) != try_parse(pin.version):
                held.append(name)
                detail = (f"names Composer {pin.version} in its tag, but that image is Composer {actual}: "
                          "the tag and the digest disagree")
                continue
            theirs = try_parse(actual) if actual else (try_parse(pin.version) if pin is not None else None)
            if mine is None or (theirs is not None and theirs >= mine):
                continue
            held.append(name)
            named = actual or (pin.version if pin is not None else "")
            detail = (
                f"now names Composer {named}, older than the running {seen[running]}"
                if theirs is not None else
                f"now names an image whose Composer release cannot be read (running: {seen[running]})"
            )
        if held:
            one = len(held) == 1
            self._leave_out(held, (
                f"{join(held)} {'was' if one else 'were'} left as {'it is' if one else 'they are'}: "
                f"{defined[held[0]]} {detail}. Run './start.sh agent update', which verifies the channel's "
                "release, or 'check --beta' / 'check --stable' to switch on purpose."
            ))
        self.warn_pair_behind_deployer([name for name in candidates if name not in held], seen, containers)
        return held

    def warn_pair_behind_deployer(self, services: List[str], seen: Dict[str, str], containers: Dict[str, str]) -> None:
        """Say so when the resident pair stays on an older Composer than this deployer (C1-11).

        A plain `./start.sh` never moves the pair forward on its own (only its pin
        does), so a pair left on an old moving tag used to stay there silently.
        """
        from ..stack_lifecycle import join
        from ..versions import try_parse

        deployer = try_parse(self.composer_version)
        if deployer is None:
            return
        behind, version = [], ""
        for name in services:
            container = containers.get(name)
            if not container:
                continue
            found, out, _ = self.run_command(["docker", "inspect", "--format", "{{.Image}}", container], timeout=15)
            image = out.strip() if found else ""
            if not image:
                continue
            if image not in seen:
                seen[image] = self._composer_image_version(image)
            parsed = try_parse(seen[image])
            if parsed is not None and parsed < deployer:
                behind.append(name)
                version = seen[image]
        if not behind:
            return
        one = len(behind) == 1
        warnings = getattr(self, "deploy_warnings", None)
        if warnings is None:
            warnings = self.deploy_warnings = []
        warnings.append(
            f"{join(behind)} run{'s' if one else ''} Composer {version}, older than this deployer "
            f"({self.composer_version}). Run './start.sh agent update' to move "
            f"{'it' if one else 'them'} to the channel's signed release."
        )
