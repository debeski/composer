"""Which DjangoLux and Django the stack runs and its image holds, and whether they are new enough for the stack files and free of known security faults."""

import json
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from .. import django_advisories, media_migration, stack_layout, worker_migration
from ..agent_installer import version_text
from ..container_names import container_flags
from .findings import _result, FAIL, OK, WARN

# First DjangoLux whose inline updates Composer can drive end to end.
DLUX_COMPOSER_UPDATER_MIN = (1, 8, 0)
# DjangoLux drops Celery and its stack contract stops tolerating docker-socket-proxy.
CELERY_DROPPED_FLOOR = (1, 18, 0)


class DluxReleaseMixin:
    """Reads the DjangoLux and Django versions and judges them."""

    def _dlux_runtime_version(self, service: Optional[str] = None):
        """(major, minor, patch) of the dlux baked into the service's image, read
        with `dlux --version` in a throwaway container that mounts nothing and has
        no network. It works while the service is crash-looping and starts
        nothing else. `compose run` gave the probe the service's mounts, so a
        plain `check` on a stack that never started created its named volumes
        and bind folders. An image that would have to be built is not built.
        Returns None when it can't be determined."""
        from ..agent_installer import parse_dlux_version

        out = self._python_in_image(service, ["-m", "dlux", "--version"])
        return parse_dlux_version(out) if out is not None else None

    def _baked_dlux_release(self) -> str:
        """The DjangoLux the app image bakes, named as the supervisor names it
        (prereleases included), or '' when it can't be read."""
        from ..dlux_package_cli import BAKED_VERSION_SCRIPT
        from ..versions import try_parse

        out = self._python_in_image("web" if "web" in set(self.services) else None, ["-c", BAKED_VERSION_SCRIPT])
        lines = [line.strip() for line in str(out or "").splitlines() if line.strip()]
        return lines[-1] if lines and try_parse(lines[-1]) is not None else ""

    def _python_in_image(self, service: Optional[str], arguments: List[str]) -> Optional[str]:
        """``python <arguments>`` in a throwaway container of ``service``'s image
        (see ``_dlux_runtime_version``): its output, or None."""
        from ..app_permissions import service_image

        service = service or (
            "dlux-updater" if "dlux-updater" in set(self.services) else "web"
        )
        config = self.compose_config_json() or {}
        image = service_image(config, service)
        if not image:
            return None
        spec = (config.get("services") or {}).get(service) or {}
        pull = "missing" if spec.get("image") else "never"
        ok, out, _err = self.run_command(
            ["docker", "run", "--rm", "--pull", pull, "--network", "none",
             "--cap-drop", "ALL", "--security-opt", "no-new-privileges:true",
             *container_flags("image-check"), "--entrypoint", "python", image, *arguments],
            timeout=60,
        )
        return out if ok else None

    def _running_dlux_version(self):
        """(major, minor, patch) of the DjangoLux serving requests: the active
        inline release on the runtime volume, else the one baked into the image."""
        from ..agent_installer import parse_dlux_version

        if "web" in set(self.services):
            ok, out, _ = self.run_docker_compose(
                ["exec", "-T", "web", "cat", "/opt/dlux-runtime/state/active.json"], timeout=10
            )
            if ok:
                try:
                    active = json.loads(out)
                except ValueError:
                    active = {}
                if isinstance(active, dict) and active.get("source") == "volume":
                    return parse_dlux_version(active.get("version"))
            return self._dlux_runtime_version("web")
        return self._dlux_runtime_version()

    def _dlux_after_start(self, baked):
        """The DjangoLux ``web`` starts on: the runtime volume's active release when the image's supervisor serves
        it (``effective_target``), else ``baked``. ``_running_dlux_version`` asks ``web`` itself, so with ``web``
        stopped it only knows the image."""
        from ..agent_installer import parse_dlux_version
        from ..downgrade_guard import effective_target

        state = self.runtime_state(self.runtime_volume())
        return parse_dlux_version(effective_target({"dlux": version_text(baked)}, state)["dlux"]) or baked

    def _check_image_floor(self) -> Optional[Dict[str, Any]]:
        """Is the stack's DjangoLux new enough for the layout its files declare?

        Files newer than the image (an image rolled back under files ``check
        --fix`` moved on) look right to every layout check: a ``worker`` running
        ``dlux_worker`` on a DjangoLux without it crash-loops, and a proxy that
        asks DjangoLux about private files refuses every one when it cannot
        answer. None when the layout or the version cannot be read.
        """
        schema, _why = stack_layout.layout_schema(Path("."), self._maintenance_compose_files())
        placed = schema is not None and schema >= 4
        needs = [(media_migration.MEDIA_ACCESS_FLOOR, "the private /media/ route, which asks DjangoLux before "
                  "serving a stored file (stack schema 4)")] if placed else []
        # The worker needs it whatever proxy file keeps the layout below schema 5.
        if (placed and schema >= 5) or (
            worker_migration.WORKER in self.services
            and worker_migration.runs_dlux_worker(Path("."), self._maintenance_compose_files())
        ):
            needs.append((worker_migration.WORKER_FLOOR, "the worker service, which runs 'manage.py dlux_worker' "
                          "(stack schema 5)"))
        running = self._running_dlux_version()
        if running is None or not needs:
            return None
        unmet = [(floor, what) for floor, what in needs if tuple(running) < floor]
        if unmet:
            running = self._dlux_after_start(running)
            unmet = [(floor, what) for floor, what in needs if tuple(running) < floor]
        version = version_text(running)
        if not unmet:
            return _result(
                OK, "image-floor", f"DjangoLux {version} has what the stack files need (stack schema {schema}).",
            ) if placed else None
        floor = version_text(max(item[0] for item in unmet))
        return _result(
            FAIL,
            "image-floor",
            f"The stack files need DjangoLux {floor} or later for " + " and ".join(what for _, what in unmet)
            + f", but the stack runs DjangoLux {version}. They are newer than the image (an image rolled back "
            "under files 'check --fix' moved on, for example).",
            fix=f"Deploy a project image on DjangoLux {floor} or later, or put back the stack files that match this "
            "image (the originals Composer replaced are under .xclude/composer-check/).",
            manual=f"deploy an image on DjangoLux {floor} or later, or restore the stack files that match this image",
        )

    def _check_django_advisories(self) -> Optional[Dict[str, Any]]:
        """Is the image's Django missing published security fixes? None when its version cannot be read."""
        out = self._python_in_image("web" if "web" in set(self.services) else None, ["-c", django_advisories.VERSION_SCRIPT])
        lines = [line.strip() for line in str(out or "").splitlines() if line.strip()]
        version = lines[-1] if lines else ""
        verdict = django_advisories.assess(version)
        if verdict is None:
            return None
        state, target = verdict
        known = f"as published up to {django_advisories.AS_OF}"
        if state == django_advisories.CURRENT:
            return _result(OK, "django-security", f"The project image has Django {version}: no missing security fix, {known}.")
        missing = (
            f"lacks security fixes ({known})" if state == django_advisories.BEHIND
            else "is of a series that no longer gets security fixes"
        )
        return _result(
            WARN,
            "django-security",
            f"The project image has Django {version}, which {missing}. An inline DjangoLux update does not change Django.",
            fix=f"Rebuild the project image with Django {target} or later (allow it in requirements.txt, build without "
            "the cache), then deploy it.",
            manual=f"rebuild the project image with Django {target} or later, then deploy it",
        )

    def _stack_on_dlux(self, floor: Tuple[int, int, int]) -> bool:
        """Does this stack run, or is it about to deploy, DjangoLux ``floor`` or later?
        The running release first, then the image the Compose files name. Unknown is no."""
        cache = self.__dict__.setdefault("_stack_on_dlux_cache", {})
        if floor not in cache:
            running = self._running_dlux_version()
            if running is not None and tuple(running) >= floor:
                cache[floor] = True
            else:
                _image, configured = self._configured_dlux_version()
                cache[floor] = configured is not None and tuple(configured) >= floor
        return cache[floor]

    def _configured_dlux_version(self) -> Tuple[str, Optional[Tuple[int, int, int]]]:
        """``(image, (major, minor, patch) or None)``: the DjangoLux baked into the app
        image the Compose files name, read only when Docker already has that image.

        Its baked-version label, else ``python -m dlux --version`` in a throwaway
        container without network. Nothing is pulled.
        """
        from ..agent_installer import parse_dlux_version
        from ..app_permissions import app_image
        from ..downgrade_guard import label_versions

        image = app_image(self.compose_config_json() or {})
        if not image:
            return "", None
        labels = self.image_labels(image)
        if labels is None:
            return image, None
        baked = label_versions(labels).get("dlux")
        if baked:
            return image, parse_dlux_version(baked)
        ok, out, _err = self.run_command(
            ["docker", "run", "--rm", "--pull", "never", "--network", "none", *container_flags("image-check"),
             "--entrypoint", "python", image, "-m", "dlux", "--version"],
            timeout=60,
        )
        return image, (parse_dlux_version(out) if ok else None)
