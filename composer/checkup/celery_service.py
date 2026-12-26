"""The project's own celery service: whether its image can run it, and what check says about it."""

import json
from typing import Any, Dict, Optional

from ..container_names import container_flags
from .dlux_release import CELERY_DROPPED_FLOOR
from .findings import _result, WARN


class CeleryServiceMixin:
    # Does the image celery runs have Celery and the app celery's command names?
    # Only module lookups: nothing of the project is imported but the package the
    # app lives in. Celery also takes module.attribute: a module counts by itself,
    # a package only with the attribute.
    CELERY_PROBE = """import importlib.util,json,sys
def spec(name):
 try: return importlib.util.find_spec(name)
 except Exception: return None
def there(app):
 if spec(app.split(':')[0]): return True
 parent,_,attribute=app.rpartition('.')
 if ':' in app or not parent: return False
 found=spec(parent)
 return bool(found) and (found.submodule_search_locations is None or hasattr(sys.modules.get(parent),attribute))
app=sys.argv[1] if len(sys.argv)>1 else ''
out={'celery':importlib.util.find_spec('celery') is not None,'app':None}
if out['celery'] and app: out['app']=there(app)
print(json.dumps(out))
"""

    @staticmethod
    def _celery_app(command) -> str:
        tokens = command if isinstance(command, list) else str(command or "").split()
        tokens = [str(token) for token in tokens]
        for index, token in enumerate(tokens):
            if token in ("-A", "--app") and index + 1 < len(tokens):
                return tokens[index + 1]
            if token.startswith("--app="):
                return token.split("=", 1)[1]
            if token.startswith("-A") and len(token) > 2:
                return token[2:]
        return ""

    def _celery_unusable(self) -> str:
        """Why celery cannot run in its image (no Celery, or no such app), or ``""``.

        Asked once per run, and only of a schema 5 stack (worker and celery), or
        one ``check --fix`` is bringing to schema 5. Runs celery's image alone, so
        an image Docker has not pulled is simply not probed.
        """
        cached = getattr(self, "_celery_probe_cache", None)
        if cached is not None:
            return cached
        reason, self._celery_missing = "", False
        config = self.compose_config_json() or {}
        services = config.get("services") if isinstance(config, dict) else None
        celery = services.get("celery") if isinstance(services, dict) else None
        image = celery.get("image") if isinstance(celery, dict) else None
        if isinstance(image, str) and image:
            app = self._celery_app(celery.get("command"))
            # The bare image, not `compose run`: no init containers, mounts,
            # environment or network, so the probe cannot change anything.
            ok, out, _err = self.run_command(
                ["docker", "run", "--rm", "--pull", "never", "--network", "none", *container_flags("celery-check"),
                 *(["-w", str(celery["working_dir"])] if celery.get("working_dir") else []),
                 "--entrypoint", "python", image,
                 "-c", self.CELERY_PROBE, *([app] if app else [])],
                timeout=90,
            )
            try:
                probe = json.loads(out.strip().splitlines()[-1]) if ok and out.strip() else {}
            except ValueError:
                probe = {}
            if probe.get("celery") is False:
                reason, self._celery_missing = "The project image has no Celery, so celery cannot start.", True
            elif probe.get("app") is False:
                reason = f"The project image has no Celery app '{app}', so celery cannot start."
        self._celery_probe_cache = reason
        return reason

    CELERY_BY_HAND = (
        "move the project's tasks to @dlux.taskrunner.task and their schedule to DLUX_TASK_SCHEDULE, "
        "then remove the celery service, celery.py and the CELERY_* settings by hand "
        "(DjangoLux docs/task-runner.md, \"Moving project tasks from Celery\")"
    )

    def _check_celery(self) -> Optional[Dict[str, Any]]:
        """On a schema 5 stack, celery runs only the project's own tasks. From DjangoLux
        1.18.0, WARN that DjangoLux no longer supports that; offer --fix only when it
        cannot run."""
        if not {"worker", "celery"} <= set(self.services):
            return None
        reason = self._celery_unusable()
        if not reason:
            if not self._stack_on_dlux(CELERY_DROPPED_FLOOR):
                return None
            return _result(
                WARN,
                "celery",
                "celery runs the project's own tasks. DjangoLux no longer supports Celery for project "
                "tasks; its tasks run in worker, which can run the project's too.",
                fix="Move the project's tasks to the DjangoLux task manager, then remove celery by hand.",
                manual=self.CELERY_BY_HAND,
            )
        return _result(
            WARN,
            "celery",
            f"{reason} DjangoLux runs its tasks in worker; celery only ran the project's own, and this "
            "image has none, so the container restarts for good.",
            fix="Run './start.sh check --fix' to remove celery from the Compose files (archived first).",
        )
