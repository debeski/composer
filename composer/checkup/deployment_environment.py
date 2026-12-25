"""The environment a deployment runs with: the secrets file's values loaded into this process for one block of work, then taken out again."""

import os
from contextlib import contextmanager
from typing import Dict


class DeploymentEnvironmentMixin:
    def _compose_env_with_secrets(self) -> Dict[str, str]:
        """The compose environment plus the secrets file's values, so a recreate never runs on defaults."""
        environment = self.build_compose_env()
        for candidate in self.plaintext_env_candidates():
            try:
                environment.update(self.parse_env_file(candidate))
                break
            except (OSError, ValueError):
                continue
        # An answer of this run, whichever file it went to.
        environment.update(getattr(self, "_written_secrets", None) or {})
        if self.dev_mode:
            own = self.build_compose_env()
            environment.update({key: own[key] for key in ("NGINX_PORT", "DEBUG", "DEBUG_STATUS") if key in own})
        return environment

    @contextmanager
    def _deployment_environment(self):
        """``(ok, error)``: the deployment's secrets in this process's environment, then restored.

        Containers are built from the interpolated Compose model, so without the
        secrets a recreated one would run on Compose defaults (a placeholder
        SECRET_KEY, default database credentials). Values a question wrote to the
        secrets file in this run are added too: ``./start.sh`` handed over the
        file as it was when the run started.
        """
        saved = dict(os.environ)
        loaded = list(getattr(self, "loaded_secrets", []) or [])
        try:
            try:
                ok, error = self.resolve_secrets()
            except Exception as exc:  # an unreadable file is reported, never fatal here
                ok, error = False, str(exc)
            for key, value in (getattr(self, "_written_secrets", None) or {}).items():
                os.environ[key] = value
            yield ok, error
        finally:
            for key in set(os.environ) - set(saved):
                os.environ.pop(key, None)
            for key, value in saved.items():
                if os.environ.get(key) != value:
                    os.environ[key] = value
            self.loaded_secrets = loaded
