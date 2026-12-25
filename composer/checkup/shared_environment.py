"""Which services merge the Compose file's x-environment block, found by comparing the resolved model with and without a probe line."""

import json
import re
from pathlib import Path

from .. import stack_lifecycle
from ..safe_files import read_stack_text


class SharedEnvironmentMixin:
    # The x-environment mergers when the Compose model cannot say (see below).
    _SHARED_ENVIRONMENT = ("web", "worker", "celery", "smtp-relay")
    _SHARED_PROBE_KEY = "COMPOSER_SHARED_ENVIRONMENT_PROBE"

    def _shared_environment_services(self) -> set:
        """The services that merge ``x-environment``, by the same model diff ``_finish_fix`` recreates by.

        A scratch copy of the file that defines the block gains one probe line,
        and the resolved models with and without it are compared one service at a
        time: each service whose definition changes is one a repair to the block
        recreates. Older stacks also merge it into db, which a fixed list missed.
        Falls back to ``_SHARED_ENVIRONMENT`` when Compose cannot say.
        """
        import tempfile

        fallback = set(self._SHARED_ENVIRONMENT)
        files = [str(name) for name in (getattr(self, "active_compose_files", None) or [])]
        header = re.compile(r"(?m)^x-environment:[^\n]*\n")
        for index, name in enumerate(files):
            try:
                contents = read_stack_text(name)
            except OSError:
                continue
            match = header.search(contents)
            if match:
                break
        else:
            return fallback
        end = re.compile(r"(?m)^\S").search(contents, match.end())
        entry = re.compile(r"(?m)^([ \t]+)[A-Za-z_][A-Za-z0-9_]*:").search(
            contents, match.end(), end.start() if end else len(contents))
        if not entry:
            return fallback
        probed = (contents[:entry.start()] + f'{entry.group(1)}{self._SHARED_PROBE_KEY}: "1"\n'
                  + contents[entry.start():])
        project_dir = str(Path(files[0]).resolve().parent)
        saved_files = list(files)
        paused = getattr(self, "_runtime_override_paused", False)
        try:
            with tempfile.TemporaryDirectory() as scratch, self._deployment_environment():
                probe = Path(scratch) / Path(files[index]).name
                probe.write_text(probed, encoding="utf-8")
                # Without the runtime override: rewriting it for the scratch file list would touch the project.
                self._runtime_override_paused = True
                models = []
                for active in (saved_files, saved_files[:index] + [str(probe)] + saved_files[index + 1:]):
                    self.active_compose_files = active
                    ok, out, _err = self.run_docker_compose(
                        ["--project-directory", project_dir, "config", "--format", "json"], timeout=20)
                    models.append(json.loads(out) if ok else None)
        except (OSError, ValueError):
            return fallback
        finally:
            self.active_compose_files = saved_files
            self._runtime_override_paused = paused
        if not all(isinstance(model, dict) for model in models):
            return fallback
        before, after = (stack_lifecycle.definitions(model) for model in models)
        changed = set(stack_lifecycle.changes(before, after)["changed"])
        return changed or fallback

    def _celery_env_carriers(self, owners) -> set:
        """The services whose environment loses a CELERY_* line: its own service, or each merger of its block."""
        carriers = {name for name in owners if not str(name).startswith("x-")}
        if any(str(name).startswith("x-") for name in owners):
            carriers |= self._shared_environment_services()
        return carriers
