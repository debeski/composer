"""The private Compose file added last to every command: the version, debug and secret values this run gives the services. It is rewritten when the Compose files change under it."""

import hashlib
import json
import os
import tempfile
from pathlib import Path
from typing import List, Optional, Tuple

from ..constants import COMPOSER_VERSION_SERVICES, DEFAULT_RESIDENT_SERVICE, ENV_NAME_RE, INHERITED_SECRET_KEYS_ENV


class RuntimeOverrideMixin:
    """Writes, refreshes and removes the runtime override."""

    def resident_secret_keys(self) -> List[str]:
        loaded = list(getattr(self, "loaded_secrets", []) or [])
        raw_inherited = os.environ.get(INHERITED_SECRET_KEYS_ENV, "")
        inherited = [key.strip() for key in raw_inherited.split(",")]
        return sorted(
            {
                key
                for key in loaded + inherited
                if ENV_NAME_RE.fullmatch(key) and key in os.environ
            }
        )

    def _compose_files_fingerprint(self) -> Tuple[Tuple[str, str], ...]:
        prints = []
        for file in getattr(self, "active_compose_files", None) or []:
            try:
                digest = hashlib.sha256(Path(file).read_bytes()).hexdigest()
            except OSError:
                digest = ""
            prints.append((str(file), digest))
        return tuple(prints)

    def _refresh_stale_runtime_override(self) -> None:
        """Rewrite the runtime override when the Compose files changed under it.

        It names every service the files defined when it was written. A repair
        that drops one (celery, docker-socket-proxy) would leave it naming a
        service with no image, and Compose rejects the whole project for that.
        """
        written = getattr(self, "_runtime_override_fingerprint", None)
        if written is None or not self.compose_runtime_override:
            return
        if self._compose_files_fingerprint() == written:
            return
        ok, defined, _detail = self._defined_services()
        if ok:
            self.sync_runtime_compose_override(self._select_services(defined))

    def sync_runtime_compose_override(self, services: Optional[List[str]] = None) -> bool:
        """Write the runtime override for ``services`` (default: ``self.services``)."""
        services = list(self.services if services is None else services)
        if not services:
            self.remove_runtime_compose_override()
            return True

        if self.compose_runtime_override is None:
            try:
                # Compose reads overrides client-side, so this file does not
                # need to live in (or be writable through) the project mount.
                fd, path = tempfile.mkstemp(
                    prefix=".composer-runtime-",
                    suffix=".compose.yml",
                )
                os.close(fd)
                self.compose_runtime_override = Path(path)
            except OSError as exc:
                self.last_runtime_diagnostic = (
                    f"Failed to create Composer runtime override: {exc}"
                )
                return False

        lines = ["services:"]
        resident_service = os.environ.get(
            "COMPOSER_WATCH_SELF_SERVICE", DEFAULT_RESIDENT_SERVICE
        ).strip()
        version_readers = set(COMPOSER_VERSION_SERVICES) | {resident_service}
        secret_keys = self.resident_secret_keys()
        for service in services:
            service_env = []
            if service in version_readers:
                service_env.append(
                    f"      COMPOSER_VERSION: {json.dumps(self.composer_version)}"
                )
            if service == resident_service and secret_keys:
                service_env.append(
                    f"      {INHERITED_SECRET_KEYS_ENV}: "
                    f"{json.dumps(','.join(secret_keys))}"
                )
                service_env.extend(
                    f"      {json.dumps(key)}: {json.dumps(os.environ[key])}"
                    for key in secret_keys
                )
            if self.dev_mode:
                # Override file is applied last, so this wins over any DEBUG the
                # project's compose files declare for the service.
                service_env.append(f"      DEBUG: {json.dumps('True')}")
                service_env.append(f"      DEBUG_STATUS: {json.dumps('True')}")
            if getattr(self, "skip_config", False):
                service_env.append('      DLUX_SKIP_CONFIG_IMPORT: "True"')
            if not service_env:
                continue
            lines.extend(
                [
                    f"  {service}:",
                    "    environment:",
                    *service_env,
                ]
            )

        if len(lines) == 1:
            lines = ["services: {}"]
        try:
            self.compose_runtime_override.write_text("\n".join(lines) + "\n", encoding="utf-8")
        except Exception as exc:
            self.last_runtime_diagnostic = f"Failed to write Composer runtime override: {exc}"
            return False

        self._runtime_override_fingerprint = self._compose_files_fingerprint()
        return True

    def remove_runtime_compose_override(self):
        if not self.compose_runtime_override:
            return
        try:
            self.compose_runtime_override.unlink(missing_ok=True)
        except Exception:
            pass
        self.compose_runtime_override = None
