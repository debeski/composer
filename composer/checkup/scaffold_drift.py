"""What a stack walked forward by `check --fix` still lacks from the current DjangoLux scaffold in its own Dockerfile, entrypoint and Compose files."""

import os
import re
from pathlib import Path
from typing import Any, Dict, List, Optional

from .. import app_permissions
from .findings import _result, OK, WARN


class ScaffoldDriftMixin:
    """The scaffold-drift finding."""

    _DB_MERGE = re.compile(r"^  db:[ \t]*(?:#.*)?$((?:\n(?:    .*|[ \t]*(?:#.*)?))*)", re.MULTILINE)
    _WEB_SERVER = re.compile(
        r"(?<![\w./-])(?:python[0-9.]*\s+(?:-m\s+)?)?(gunicorn|uvicorn|daphne|hypercorn|manage\.py\s+runserver)(?![\w.-])"
    )
    _SHELL_STATEMENT = re.compile(r"\n|;|&&|\|\||\||\bthen\b|\belse\b|\bdo\b|\(|\{")
    _EXEC = re.compile(r"\s*(?:\w+=\S*\s+)*exec\s[^&]*")
    # What a shell prints is not what it runs.
    _PRINTED = re.compile(
        r"""(?<![\w./-])(echo|printf)\b(?:[ \t]+(?:"(?:\\.|[^"\\])*"|'[^']*'|[^\s;&|<>()"']+))*"""
    )
    _SHELLS = ("sh", "bash", "dash", "ash", "zsh")

    @classmethod
    def _servers_without_exec(cls, command: Any) -> List[str]:
        """The servers a shell in ``command`` starts as its child (no ``exec``), so a stop signal stops only the shell."""
        import shlex

        if isinstance(command, str):
            try:
                argv = shlex.split(command)
            except ValueError:
                return []
        elif isinstance(command, list):
            argv = [str(item) for item in command]
        else:
            return []
        scripts = [
            argv[index + 1] for index in range(1, len(argv) - 1)
            if re.fullmatch(r"-[a-z]*c", argv[index]) and os.path.basename(argv[index - 1]) in cls._SHELLS
        ]
        found: List[str] = []
        for script in scripts:
            script = cls._PRINTED.sub(r"\1", script)
            for match in cls._WEB_SERVER.finditer(script):
                bounds = list(cls._SHELL_STATEMENT.finditer(script, 0, match.start()))
                before = script[bounds[-1].end() if bounds else 0:match.start()]
                if not cls._EXEC.fullmatch(before):
                    name = re.sub(r"\s+", " ", match.group(1))
                    if name not in found:
                        found.append(name)
        return found

    def _check_scaffold_drift(self) -> Optional[Dict[str, Any]]:
        """What a stack walked forward by ``check --fix`` still lacks from the current scaffold.

        ``check --fix`` repairs the Compose and proxy files; the project's
        Dockerfile and entrypoint are the operator's. These are the gaps that
        matter once the app image runs as a non-root uid, plus the database
        receiving the app's shared environment, ``CELERY_*`` keys nothing reads
        once Celery is gone, and a ``web`` shell that starts its server without
        ``exec``. The Compose gaps are judged in a deploy folder too; the source
        gaps only where a Dockerfile or entrypoint.sh is present. None when
        neither has anything to say.
        """
        from .. import celery_env

        gaps: List[str] = []
        compose_gaps: List[str] = []
        manual: List[str] = []
        dockerfile, entrypoint, manage = Path("Dockerfile"), Path("entrypoint.sh"), Path("manage.py")
        try:
            docker_text = dockerfile.read_text(encoding="utf-8", errors="replace") if dockerfile.is_file() else ""
            entry_text = entrypoint.read_text(encoding="utf-8", errors="replace") if entrypoint.is_file() else ""
            manage_text = manage.read_text(encoding="utf-8", errors="replace") if manage.is_file() else ""
        except OSError:
            return None
        source = bool(docker_text or entry_text)
        if "execute_from_command_line" in manage_text and "resolve_release" not in manage_text:
            gaps.append(
                "manage.py does not resolve the active inline release (dlux.updater.supervisor.resolve_release), so "
                "a command run outside the runtime supervisor (an operator's collectstatic, for example) uses the "
                "image's DjangoLux instead of the one the site runs"
            )
        config = self.compose_config_json() or {}
        if docker_text:
            mounts = sorted({
                str(volume.get("target"))
                for service in app_permissions.app_services(config)
                for volume in ((config.get("services") or {}).get(service) or {}).get("volumes") or []
                if isinstance(volume, dict) and volume.get("target") and not volume.get("read_only")
                and str(volume.get("target")).startswith(("/app/", "/opt/dlux-runtime"))
            })
            prepared = " ".join(
                line for line in docker_text.replace("\\\n", " ").splitlines() if re.search(r"chmod\b.*g\+\S*w", line)
            )
            unprepared = [target for target in mounts if not re.search(rf"(?<![\w/.-]){re.escape(target)}(?![\w/.-])", prepared)]
            if mounts and not prepared:
                gaps.append(
                    "the Dockerfile does not prepare the app's mount points (mkdir, group 0, chmod g+rwX), so a "
                    "non-root image's fresh volumes start root 0755"
                )
            elif unprepared:
                gaps.append(f"the Dockerfile does not prepare {', '.join(unprepared)} (chmod g+rwX)")
        if entry_text:
            if not re.search(r"^\s*umask\s+0?002\b", entry_text, re.MULTILINE):
                gaps.append("entrypoint.sh does not set 'umask 0002', so files the app writes are not group-writable")
            if "dlux.mount_access gate" not in entry_text:
                gaps.append(
                    "entrypoint.sh does not run 'python -m dlux.mount_access gate', so a non-root app that cannot use "
                    "its data fails later, on uploads, instead of at start"
                )
            if re.search(r"""^[ \t]*["']?\$(?:@|\{@\})["']?[ \t]*(?:#.*)?$""", entry_text, re.MULTILINE):
                gaps.append(
                    "entrypoint.sh runs the command as its child (\"$@\" without exec), so a stop signal reaches the "
                    "shell, not the server, and the container is killed after its grace period"
                )
        source_gaps = bool(gaps)
        if source_gaps:
            manual.append("copy the missing lines from a fresh 'python -m dlux startproject' by hand, then rebuild "
                          "the image")
        compose = next((c for c in self._maintenance_compose_files() if Path(c).is_file()), "")
        if compose:
            try:
                block = self._DB_MERGE.search(Path(compose).read_text(encoding="utf-8", errors="replace"))
            except OSError:
                block = None
            if block and re.search(r"^\s*<<:\s*\*", block.group(1), re.MULTILINE):
                compose_gaps.append(f"db in {compose} merges the shared x-environment block, so the database "
                                    "container receives the app's secrets (SECRET_KEY, mail and registry logins)")
                manual.append(f"give db its own environment in {compose} instead of merging x-environment")
        web = ((config.get("services") or {}).get("web") or {}) if isinstance(config, dict) else {}
        servers = self._servers_without_exec(web.get("command"))
        if servers:
            compose_gaps.append(
                f"web's command starts {' and '.join(servers)} from a shell without 'exec', so a stop or restart "
                "signal reaches the shell, not the server, and the container is killed after its grace period"
            )
            manual.append(f"put 'exec ' before {' and '.join(servers)} in web's command, as DjangoLux's scaffold "
                          "does, then ./start.sh")
        try:
            celery_state = celery_env.inspect(".", self._maintenance_compose_files())
        except (OSError, ValueError):
            celery_state = {"removable": [], "held": []}

        def where(entries) -> str:
            places: Dict[str, List[str]] = {}
            for name, owner, key, *_rest in entries:
                places.setdefault(f"{owner} in {name}", []).append(key)
            return "; ".join(f"{', '.join(dict.fromkeys(keys))} ({place})" for place, keys in places.items())

        if celery_state["removable"]:
            compose_gaps.append(
                "no service runs Celery, but the Compose files still pass the old scaffold's "
                + where(celery_state["removable"]) + "; './start.sh check --fix' removes them"
            )
        if celery_state["held"]:
            reasons = {reason for *_rest, reason in celery_state["held"]}
            why = []
            if "value" in reasons:
                why.append("not the old scaffold's value, so the app may read it")
            if "shared" in reasons:
                why.append("in a block db or another non-app service also merges, which would be recreated")
            compose_gaps.append(
                "no service runs Celery, but the Compose files still pass " + where(celery_state["held"])
                + " (" + "; ".join(why) + ")"
            )
            manual.append(
                "remove the CELERY_* lines from the Compose files by hand once settings.py no longer reads them "
                "(DjangoLux's docs/task-runner.md, 'Moving project tasks from Celery'), then ./start.sh"
            )
        gaps.extend(compose_gaps)
        if not gaps:
            if not source:
                return None
            return _result(OK, "scaffold-drift", "The Dockerfile, entrypoint and Compose files match the current "
                           "scaffold's non-root preparation, task worker and server start.")
        steps = []
        if source_gaps:
            steps.append("Compare with a fresh 'python -m dlux startproject' (DjangoLux's docs/stack-schema.md) and "
                         "copy the missing lines by hand, then rebuild the project image.")
        if compose_gaps:
            steps.append("Edit the Compose lines named by hand ('check --fix' removes only the old scaffold's "
                         "CELERY_* lines nothing reads).")
        return _result(
            WARN,
            "scaffold-drift",
            "This stack lacks parts of the current DjangoLux scaffold: "
            + "; ".join(gaps) + ".",
            fix=" ".join(steps),
            manual="; ".join(manual) or "remove the CELERY_* lines named from the Compose files by hand, then ./start.sh",
        )
