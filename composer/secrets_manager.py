"""The secrets file: where it is, reading it, and giving its values to Compose for one run."""

import os
import shlex
import stat
from pathlib import Path
from typing import Dict, List, Optional, Set, Tuple

from . import env_file
from .constants import ENV_NAME_RE, INHERITED_SECRET_KEYS_ENV
from .subprocess_runner import SubprocessRunnerMixin

# Searched in order; first existing/complete match wins.
PLAINTEXT_ENV_CANDIDATES = (".env", "secrets/.env", ".secrets/.env")

# The values DjangoLux's generated secrets file supplies (mirrors the keys of
# dlux/scaffold/templates/project/.secrets/.env.tmpl). compose.yml reads each with
# a ``${VAR:-default}`` fallback, so without the file a deploy comes up on those
# defaults: a published placeholder secret key and default database credentials.
SECRETS_FILE_KEYS = frozenset({
    "DJANGO_SECRET_KEY", "DLUX_KEY", "WEB_IMAGE", "POSTGRES_USER", "POSTGRES_PASSWORD", "ADMIN_PASS",
    "BASE_URL", "ALLOWED_URLS", "ALLOWED_HOSTS", "TIME_ZONE",
    "NGINX_PORT", "NGINX_SERVER_NAME", "NGINX_MAX_SIZE",
    "CADDY_PORT", "CADDY_SITE_ADDRESS", "CADDY_MAX_SIZE", "CADDY_BIND", "CADDY_HTTPS", "CADDY_ACME_EMAIL",
    "DEFAULT_FROM_EMAIL", "SMTP_RELAY_HOST", "SMTP_RELAY_PORT", "SMTP_RELAY_USE_TLS",
    "SMTP_RELAY_USE_SSL", "SMTP_RELAY_USER", "SMTP_RELAY_PASSWORD", "SMTP_RELAY_TLS_VERIFY",
    "SMTP_RELAY_CA_FILE",
    "DLUX_GOOGLE_ID", "DLUX_GOOGLE_SECRET", "DLUX_APPLE_ID",
    "DLUX_APPLE_TEAM", "DLUX_APPLE_KEY_ID", "DLUX_APPLE_KEY_FILE",
})
# Listed first in a report: the ones whose default is a credential.
CREDENTIAL_KEYS = ("DJANGO_SECRET_KEY", "DLUX_KEY", "POSTGRES_PASSWORD", "ADMIN_PASS", "POSTGRES_USER", "SMTP_RELAY_PASSWORD",
                   "DLUX_GOOGLE_SECRET")


class SecretsMixin(SubprocessRunnerMixin):
    loaded_secrets: List[str]

    # --- env value helpers -------------------------------------------------

    def parse_env_file(self, path) -> Dict[str, str]:
        """Read a dotenv file into a dict, each value as ``--env-file`` gives it (``env_file``).

        Raises ``OSError``/``ValueError`` if the file exists but cannot be read
        or decoded (permissions, Docker userns-remap, bad encoding). Callers
        must not treat an unreadable secrets file as an empty one — doing so
        lets a deploy fall through to the compose's ``${VAR:-default}``
        fallbacks (e.g. default DB credentials).
        """
        return env_file.parse(Path(path).read_bytes().decode("utf-8"))

    def apply_env_values(self, values: Dict[str, str]):
        for k, v in values.items():
            os.environ[k] = v
            self.loaded_secrets.append(k)

    # --- source discovery / resolution -------------------------------------

    def plaintext_env_candidates(self) -> List[Path]:
        candidates = []
        for name in PLAINTEXT_ENV_CANDIDATES:
            path = Path(name)
            try:
                if stat.S_ISCHR(path.stat().st_mode):
                    continue  # /dev/null: composer-agent's cover over the file
            except FileNotFoundError:
                continue
            except OSError:
                # Inaccessible parents must produce an access failure, not "no secrets".
                pass
            candidates.append(path)
        return candidates

    def unsupplied_secrets_file_keys(self) -> List[str]:
        """Secrets-file keys the active compose files read that nothing supplies.

        Only meaningful when no secrets file exists: each key the compose files
        interpolate, minus those the environment (or the launcher's inherited
        secrets) provides. Credentials first, then alphabetically.
        """
        from .config import _COMMENT_RE, _ESCAPED_DOLLAR_RE, _VAR_REF_RE

        referenced = set()
        for file in getattr(self, "active_compose_files", None) or []:
            try:
                text = Path(file).read_text(encoding="utf-8", errors="replace")
            except OSError:
                continue
            scannable = _ESCAPED_DOLLAR_RE.sub("", _COMMENT_RE.sub(r"\1", text))
            referenced.update(braced or bare for braced, _op, bare in _VAR_REF_RE.findall(scannable))
        supplied = set(os.environ) | set(self.inherited_secret_keys() or [])
        missing = (referenced & SECRETS_FILE_KEYS) - supplied
        return [key for key in CREDENTIAL_KEYS if key in missing] + sorted(missing - set(CREDENTIAL_KEYS))

    def inherited_secret_keys(self) -> Optional[List[str]]:
        raw = os.environ.get(INHERITED_SECRET_KEYS_ENV)
        if raw is None:
            return None
        return list(
            dict.fromkeys(
                key.strip()
                for key in raw.split(",")
                if ENV_NAME_RE.fullmatch(key.strip())
            )
        )

    def mapped_host_uid(self) -> Optional[int]:
        """Return the host UID backing this process, including userns-remap."""
        geteuid = getattr(os, "geteuid", None)
        if geteuid is None:
            return None
        try:
            mappings = Path("/proc/self/uid_map").read_text(encoding="utf-8")
        except (OSError, ValueError):
            return None

        effective_uid = geteuid()
        for line in mappings.splitlines():
            try:
                container_start, host_start, length = map(int, line.split())
            except (TypeError, ValueError):
                continue
            if container_start <= effective_uid < container_start + length:
                return host_start + (effective_uid - container_start)
        return None

    def unreadable_secret_hint(self, path: Path, *, mapped_uid=None) -> str:
        if mapped_uid is None:
            mapped_uid = self.mapped_host_uid()
        if mapped_uid is None:
            return (
                "   Check the file and parent-directory permissions/ownership. "
                "Refusing to deploy on compose defaults."
            )

        parent = shlex.quote(str(path.parent))
        target = shlex.quote(str(path))
        return (
            "   This Composer process maps to "
            f"host UID {mapped_uid}. From the project root, grant only that UID "
            "access (install the host's `acl` package if `setfacl` is missing):\n"
            f"     sudo setfacl -m u:{mapped_uid}:--x {parent}\n"
            f"     sudo setfacl -m u:{mapped_uid}:r-- {target}\n"
            "   sudo asks for your Linux VM account password in the terminal, not "
            "your application password. Then run ./start.sh check again. "
            "The terminal launcher and deployment executor can have different permissions.\n"
            "   Do not make the secrets file world-readable."
        )

    def injected_compose_vars(self) -> Set[str]:
        """The variables Composer gives Compose itself, so no file has to hold them.

        ``build_compose_env`` leaves NGINX_PORT out with ``-f``. A start does not stop for that; ``check`` reports it.
        """
        return {"COMPOSER_VERSION", *(("NGINX_PORT", "DEBUG", "DEBUG_STATUS") if self.dev_mode else ())}

    def deployed_secrets(self) -> Dict[str, str]:
        """The values of the file a start loads (``resolve_secrets``), else of the first that has any. Loads nothing."""
        required = self.required_compose_vars() - self.injected_compose_vars() - set(os.environ)
        first: Dict[str, str] = {}
        for path in self.plaintext_env_candidates():
            try:
                values = self.parse_env_file(path)
            except (OSError, ValueError):
                continue
            if values and required <= set(values):
                return values
            first = first or values
        return first

    def resolve_secrets(self) -> Tuple[bool, str]:
        """Resolve secrets from a plaintext env file: use the first candidate
        (``.env`` → ``secrets/.env`` → ``.secrets/.env``) that both satisfies
        every variable required by the compose and yields at least one value.
        Sets ``self.secrets_source`` (the resolved path) on success.

        A candidate that exists but cannot be read, or that yields no values, is
        never silently accepted. ``required_compose_vars()`` excludes every
        ``${VAR:-default}`` interpolation, so a compose that defaults all of its
        secrets requires almost nothing — accepting an unreadable/empty file
        would then hand the deploy to those defaults (e.g. ``admin``/
        ``admin_pass``). Such a candidate is reported instead of loaded."""
        required = self.required_compose_vars()
        injected = self.injected_compose_vars()

        inherited_keys = self.inherited_secret_keys()
        if inherited_keys is not None:
            missing = sorted(
                key
                for key in set(inherited_keys) | (required - injected)
                if key not in os.environ
            )
            if not inherited_keys or missing:
                shown = ", ".join(missing[:8]) if missing else "(no keys declared)"
                return False, "Inherited Composer secrets are incomplete: " + shown
            self.secrets_source = "inherited launcher environment"
            return True, ""

        incomplete: Optional[Tuple[Path, List[str]]] = None
        unreadable: Optional[Tuple[Path, str]] = None
        for path in self.plaintext_env_candidates():
            try:
                values = self.parse_env_file(path)
            except (OSError, ValueError) as exc:
                if unreadable is None:
                    unreadable = (path, getattr(exc, "strerror", None) or str(exc))
                continue
            satisfied = set(values) | set(os.environ) | injected
            missing = sorted(v for v in required if v not in satisfied)
            if not missing:
                if not values:
                    # Readable but empty: accepting it would deploy on compose
                    # defaults. Record as incomplete, keep looking.
                    if incomplete is None:
                        incomplete = (path, ["(no values found in file)"])
                    continue
                self.apply_env_values(values)
                self.secrets_source = str(path)
                return True, ""
            if incomplete is None:
                incomplete = (path, missing)

        if unreadable is not None:
            path, reason = unreadable
            return False, (
                f"{path} exists but could not be read ({reason}).\n"
                f"{self.unreadable_secret_hint(path)}"
            )
        if incomplete is not None:
            path, missing = incomplete
            shown = ", ".join(missing[:8]) + (" …" if len(missing) > 8 else "")
            return False, (
                f"{path} is missing variables required by the compose: {shown}"
            )
        return False, (
            "No secrets source found.\n"
            "   Looked for a plaintext env file (.env, secrets/.env, .secrets/.env)."
        )
