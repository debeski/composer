"""Can the resident pair read the app image's registry, with the login when it needs one?"""

import json
from typing import Any, Dict, Optional

from .. import stack_files
from .findings import _result, FAIL, OK, WARN


class RegistryAccessMixin:
    """The registry-login finding."""

    @staticmethod
    def _tag_moved_note(image: str, digest: str) -> str:
        """Say so when the tag no longer names the image the last deploy recorded."""
        from ..downgrade_guard import read_deployed_image

        deployed = read_deployed_image()
        recorded = deployed.get("repo_digest", "")
        if deployed.get("image") != image or "@" not in recorded or recorded.split("@", 1)[1] == digest:
            return ""
        return (
            f" The tag now names another image than the one deployed here ({recorded}); "
            "'./start.sh update' would deploy it."
        )

    def _check_registry_login(self) -> Optional[Dict[str, Any]]:
        """Can the resident pair read WEB_IMAGE's registry, with the login when it needs one?

        composer-agent's update check and composer-executor's pulls read the login
        (``registry_login``) from their own environment, so it counts only once the
        stack passes it to both. The registry is then asked for the watched tag the
        way the agent asks. The resident check skips that request: composer-executor
        answers it and has no route to a registry.
        """
        from .. import registry, registry_login
        from ..agent_check_publication import _option_values

        name = "registry-login"
        config = self.compose_config_json() or {}
        services = config.get("services") if isinstance(config.get("services"), dict) else {}
        agent = services.get("composer-agent")
        if not isinstance(agent, dict):
            return None
        command = agent.get("command") or []
        command = command.split() if isinstance(command, str) else [str(word) for word in command]
        environments = {
            role: (services.get(role) or {}).get("environment") or {}
            for role in registry_login.REGISTRY_ROLES if isinstance(services.get(role), dict)
        }
        agent_env = {key: str(value or "") for key, value in environments.get("composer-agent", {}).items()}
        images = list(dict.fromkeys(_option_values(command, "--check-image"))) or (
            [agent_env["WEB_IMAGE"]] if agent_env.get("WEB_IMAGE") else []
        )
        if not images:
            return None
        image = images[0]
        host = registry_login.image_host(image)
        lacking = sorted(
            role for role, environment in environments.items()
            if not all(key in environment for key in registry_login.KEYS)
        )
        if registry_login.credentials(self._compose_env_with_secrets()) and lacking:
            return _result(
                WARN, name,
                f"The secrets file holds a registry login, but the stack does not pass it to {', '.join(lacking)}, "
                f"so updates of {image} are neither noticed nor pulled.",
                fix="Run './start.sh check --fix': it passes COMPOSER_REGISTRY_USERNAME, COMPOSER_REGISTRY_PASSWORD and "
                "COMPOSER_REGISTRY_HOST to composer-agent and composer-executor. Then run './start.sh' to recreate them.",
            )
        login = registry_login.credentials_for(image, agent_env)
        if getattr(self, "resident_check", False):
            with_login = "with the registry login" if login else "without a login"
            return _result(OK, name, f"The resident pair reads {image} {with_login}.")
        if self._is_local_build(image):
            return _result(OK, name, f"{image} was built on this machine and never pulled, so there is no registry to read.")
        token = agent_env.get("COMPOSER_REGISTRY_TOKEN") or None
        digest, reason = registry.tag_digest(image, token=token, credentials=login, timeout=10)
        if digest:
            how = "with the registry login" if login else ("with COMPOSER_REGISTRY_TOKEN" if token else "without a login")
            return _result(OK, name, f"{host} answers for {image} {how}.{self._tag_moved_note(image, digest)}")
        setting = (
            "Put a read-only login in the secrets file: COMPOSER_REGISTRY_USERNAME and COMPOSER_REGISTRY_PASSWORD "
            "(for GitLab, a deploy token with read_registry only), then run './start.sh' so composer-agent and "
            "composer-executor read it."
        )
        if stack_files.in_repository("."):
            setting = stack_files.in_the_settings(
                "add a read-only login, COMPOSER_REGISTRY_USERNAME and COMPOSER_REGISTRY_PASSWORD (for GitLab, a deploy "
                f"token with read_registry only), to {stack_files.SETTINGS}")["fix"]
        if reason in (registry.LOGIN_REQUIRED, registry.NOT_FOUND) and registry_login.is_bare_name(image):
            return _result(
                OK, name,
                f"{image} names no registry or namespace and Docker Hub has no official image by that name, "
                "so it is a local build with no registry to read.",
            )
        if reason == registry.LOGIN_REQUIRED:
            return _result(
                WARN, name,
                f"{host} needs a login to read {image}, and the stack passes none, so updates are neither noticed "
                "nor pulled.",
                fix=setting,
            )
        if reason == registry.LOGIN_REFUSED:
            return _result(
                FAIL, name,
                f"{host} refused the registry login for {image}, so updates are neither noticed nor pulled.",
                **stack_files.advise({
                    "fix": "Check COMPOSER_REGISTRY_USERNAME and COMPOSER_REGISTRY_PASSWORD in the secrets file (a deploy "
                    "token must be active and allowed to read this repository), then run './start.sh'.",
                }, f"correct COMPOSER_REGISTRY_USERNAME and COMPOSER_REGISTRY_PASSWORD in {stack_files.SETTINGS} (a "
                   "deploy token must be active and allowed to read this repository)"),
            )
        if reason == registry.NOT_FOUND:
            return _result(
                WARN, name,
                f"{host} has no {image}" + ("." if login else ", or hides it until a login is given."),
                fix="Check WEB_IMAGE. " + ("" if login else setting),
            )
        if reason == registry.UNREACHABLE:
            return _result(OK, name, f"{host} is not reachable from here; {image} was not checked.")
        if reason == registry.CERTIFICATE:
            return _result(
                WARN, name,
                f"Composer does not trust {host}'s certificate, so updates of {image} are not noticed. Composer's "
                "update check trusts the public certificate authorities only.",
                fix="Use a registry certificate from a public authority. For pulls, the Docker daemon also needs a "
                "private CA at /etc/docker/certs.d/<registry host>/ca.crt on the host.",
            )
        return _result(WARN, name, f"Composer could not read {image} from {host}.")

    @staticmethod
    def _is_local_build(image: str) -> bool:
        """True when the local image exists with no RepoDigest: built here, never pulled.

        DjangoLux's Updates card reads such an image as a local build and shows no
        registry warning; the check must not ask for a login it does not need.
        """
        import subprocess

        try:
            proc = subprocess.run(
                ["docker", "image", "inspect", image, "--format", "{{json .RepoDigests}}"],
                capture_output=True, text=True, timeout=20,
            )
        except (OSError, subprocess.SubprocessError):
            return False
        if proc.returncode != 0:
            return False
        try:
            digests = json.loads(proc.stdout.strip() or "null")
        except ValueError:
            return False
        return isinstance(digests, list) and not digests
