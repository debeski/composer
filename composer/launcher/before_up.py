"""What is put in order just before up: containers a killed recreate left behind, orphans, an OCR service without its engine, and the app's access to its data."""

from typing import List, Optional, Tuple

from .. import old_dlux, orphan_containers
from ..agent_installer import parse_dlux_version, version_text
from ..container_names import container_flags
from ..service_selection import scoped_service_list

#: Start of a Compose temporary name: ``<12 hex>_<project>-<service>-<n>`` (a recreate in progress).
INTERRUPTED_NAME = __import__("re").compile(r"^/?([0-9a-f]{12})_(.+)$")
#: What `python -m dlux.ocr.serve` needs: the django-lux[ocr] extra.
OCR_COMMAND = "dlux.ocr.serve"
OCR_MODULES = ("indra_ocr", "onnxruntime")
OCR_PROBE = (
    "import importlib.util, sys; "
    "missing = [m for m in sys.argv[1:] if importlib.util.find_spec(m) is None]; "
    "print('ocr-engine: ' + ('missing ' + ','.join(missing) if missing else 'present'))"
)


class BeforeUpMixin:
    """Tidies the project's containers and prepares the app's data before up."""

    def clear_interrupted_recreates(self) -> List[str]:
        """Tidy the containers a killed recreate left behind, before `up` (R2-028).

        Compose recreates a service by renaming the old container to
        ``<12 hex>_<name>``, creating the new one and removing the old. A deploy
        killed in between leaves the renamed one, and the next `up` failed on it
        ("container 2fff…_…-smtp-relay-1 has no healthcheck configured") and took
        the site down. A stopped leftover is removed (its volumes stay); a running
        one gets its own name back when that name is free. Returns what was done.
        """
        project = str((self.compose_config_json() or {}).get("name") or "").strip()
        if not project:
            return []
        ok, out, _ = self.run_command(
            ["docker", "ps", "-a", "--filter", f"label=com.docker.compose.project={project}",
             "--format", "{{.ID}} {{.Names}} {{.State}}"],
            timeout=20,
        )
        if not ok:
            return []
        rows = [line.split() for line in (out or "").splitlines() if len(line.split()) >= 3]
        names = {row[1].lstrip("/") for row in rows}
        done = []
        for container, name, state in (row[:3] for row in rows):
            match = INTERRUPTED_NAME.match(name)
            if not match:
                continue
            original = match.group(2)
            if state.lower() in {"created", "exited", "dead"}:
                removed, _, _ = self.run_command(["docker", "rm", container], timeout=30)
                if removed:
                    done.append(f"removed {name}, left {state} by an interrupted recreate")
            elif original not in names:
                renamed, _, _ = self.run_command(["docker", "rename", container, original], timeout=30)
                if renamed:
                    names.add(original)
                    done.append(f"renamed {name} back to {original}")
        if done:
            print(f"ℹ A previous deploy stopped halfway: {'; '.join(done)}.", flush=True)
            self.append_console("Interrupted recreate tidied: " + "; ".join(done))
        return done

    def warn_orphan_containers(self) -> List[str]:
        """Name the project's containers no Compose file defines any more, and leave them (E16, E28).

        Copying newer files in first retires a service without removing its
        container; `up` would leave it running unseen. Removal is
        `check --fix`'s, after its plan is confirmed.
        """
        found = self._find_orphan_containers()
        if not found or not found["orphans"]:
            return []
        orphans = found["orphans"]
        text = (
            "Containers no Compose file defines any more keep running beside the stack: "
            + orphan_containers.describe(orphans)
            + ". Run './start.sh check --fix' to remove them (volumes are kept)."
        )
        print(f"⚠ {text}", flush=True)
        self.append_console(text)
        return [entry["name"] for entry in orphans]

    def leave_out_ocr_without_engine(self) -> List[str]:
        """Leave out an OCR service whose image has no OCR engine, and stop it (R2-057).

        `docs/ocr.md` allows a project without the django-lux[ocr] extra, but the
        scaffold's `ocr` service still runs ``python -m dlux.ocr.serve`` on the app
        image, which then crash-loops and failed every `./start.sh`. The image is
        asked (``--network none``, ``--pull never``) whether it ships the engine;
        an image that cannot be asked is left to `up` as before.
        """
        config = self.compose_config_json() or {}
        scoped = scoped_service_list(self.up_service)
        held = []
        for name, spec in (config.get("services") or {}).items():
            if not isinstance(spec, dict) or name in (self.exclude_services or []):
                continue
            if scoped and name not in scoped:
                continue
            command = spec.get("command")
            text = " ".join(map(str, command)) if isinstance(command, list) else str(command or "")
            image = str(spec.get("image") or "")
            if OCR_COMMAND not in text or not image:
                continue
            ok, out, _ = self.run_command(
                ["docker", "run", "--rm", "--pull", "never", "--network", "none", *container_flags("ocr-check"),
                 "--entrypoint", "python", image, "-I", "-c", OCR_PROBE, *OCR_MODULES],
                timeout=60,
            )
            if ok and "ocr-engine: missing" in (out or ""):
                held.append(str(name))
        for name in held:
            self.run_docker_compose(["stop", name], timeout=120)
            self._leave_out([name], (
                f"{name} was left out and stopped: its image has no OCR engine (the django-lux[ocr] extra), so "
                f"'python -m {OCR_COMMAND}' cannot start. Build the image with the extra, or add "
                f"COMPOSER_EXCLUDE_SERVICES={name} to the secrets file to say so."
            ))
        return held

    def warn_old_dlux(self) -> None:
        """Name the way up on a stack whose image has a DjangoLux from before 1.16; its card cannot go there."""
        if self.gate_enabled() or not old_dlux.runs_celery_only(".", self._maintenance_compose_files()):
            return
        image, _services = self.app_image_target()
        version = parse_dlux_version(self.image_requirements(image).get("version")) if image else None
        if old_dlux.is_old(version):
            self.warn_operator(
                f"DjangoLux {version_text(version)} is from before 1.16, and its Updates card cannot bring it up to date. "
                f"To do it, {old_dlux.way_up('.')}."
            )

    def leave_out_celery_without_celery(self) -> List[str]:
        """Leave out a ``celery`` whose image has no Celery, once ``worker`` runs DjangoLux's tasks, and stop it.

        An image from DjangoLux 1.16 on has none. The start that adds ``worker`` keeps
        ``celery`` for the project's own tasks; it then restarted for good, and a deploy
        that had worked ended as failed. ``check --fix`` removes it from the files. Not where the
        image is still to be built, where only celery was asked for, or where another service needs
        it: then the health check judges it. An app the image alone does not show may still be there.
        """
        if self.dev_mode or self.build_images or not {"worker", "celery"} <= set(self.services or ()):
            return []
        scoped = scoped_service_list(self.up_service)
        if scoped and ("celery" not in scoped or set(scoped) == {"celery"}):
            return []
        defined = (self.compose_config_json() or {}).get("services") or {}
        if any("celery" in ((spec or {}).get("depends_on") or ()) for name, spec in defined.items() if name in self.services):
            return []
        if not self._celery_unusable() or not self._celery_missing:
            return []
        self.run_docker_compose(["stop", "celery"], timeout=120)
        if scoped:
            self.up_service = [name for name in scoped if name != "celery"]
        self._leave_out(["celery"], (
            "celery was left out and stopped: the project image has no Celery, and worker runs DjangoLux's tasks. "
            "'./start.sh check --fix' removes celery from the stack files."
        ))
        return ["celery"]

    def services_up_reaches(self) -> Optional[List[str]]:
        """The services ``launch_containers`` creates or starts: the ones it names and what they depend on. None: all."""
        named = scoped_service_list(self.up_service) or (list(self.services) if self.exclude_services else [])
        if not named:
            return None
        defined = (self.compose_config_json() or {}).get("services") or {}
        reached: List[str] = []
        while named:
            name = named.pop()
            if name not in reached:
                reached.append(name)
                named.extend((defined.get(name) or {}).get("depends_on") or [])
        return sorted(reached)

    def prepare_app_data(self, services: Optional[List[str]] = None) -> Tuple[bool, str]:
        """``(ready, note)``: give a non-root app image access to its data before ``up``.

        ``services`` scopes it to a recreate of those services: nothing to do
        when none of them runs the app image, and an app container outside them
        keeps running as it is.
        """
        from .. import app_permissions

        config = self.compose_config_json() or {}
        image = app_permissions.app_image(config)
        if not image:
            return True, ""
        if services is not None and not set(services) & set(app_permissions.app_services(config)):
            return True, ""
        return app_permissions.ensure_for_image(self, image, config, services=services)
