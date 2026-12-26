"""The proxy's files: mounted, accepted by the proxy itself, free of retired routes, and refusing other sites' background requests."""

import json
import os
import re
from pathlib import Path
from typing import Any, Dict, Optional

from .. import edge, fetch_metadata, proxy_cleanup, safe_files, stack_cleanup, stack_lifecycle
from ..proxy_cleanup import PROXY_ROUTE_FILES
from .findings import _result, FAIL, OK, WARN


def _proxy_complaint(text: str) -> str:
    """What a proxy says about its file, without the JSON Caddy logs it in and its warnings."""
    lines = [line.strip() for line in text.splitlines() if line.strip()]
    errors = []
    for line in lines:
        try:
            entry = json.loads(line)
        except ValueError:
            errors.append(line)
            continue
        if isinstance(entry, dict) and entry.get("level") not in ("warn", "info", "debug"):
            errors.append(str(entry.get("msg") or line))
    said = " ".join((errors or lines)[-2:])[:500]
    return said if said.endswith(".") else said + "."


def _file_at_fault(text: str, volumes, label: str) -> str:
    """The project file a proxy's complaint names (``/etc/caddy/sites/bad.caddy:2``), else ``label``."""
    root = Path(".").resolve()
    mounts = sorted(
        ((str(volume.get("target") or "").rstrip("/"), str(volume.get("source") or "")) for volume in volumes or []
         if isinstance(volume, dict) and volume.get("type") == "bind"),
        key=lambda mount: len(mount[0]), reverse=True,
    )
    for place in re.findall(r"(/[^\s:'\"]+):\d+", text):
        for target, source in mounts:
            if target and source and (place == target or place.startswith(target + "/")):
                try:
                    return "./" + str((Path(source).resolve() / place[len(target):].lstrip("/")).resolve().relative_to(root))
                except ValueError:
                    break
    return label


#: What Docker says when the host is in trouble. Anything else it refuses comes from the service as the Compose files
#: define it (its user, command, mounts), and the next start would hear the same.
_HOST_TROUBLE = re.compile(
    r"docker daemon|docker API|error during connect|no space left on device|disk quota exceeded|cannot allocate memory|"
    r"too many open files|resource temporarily unavailable|input/output error|i/o timeout|deadline exceeded|address pool|"
    r"ttrpc|connection error: desc|connection (?:refused|reset)|unexpected EOF|request returned 50[0-9]|"
    r"\b50[0-9] (?:bad gateway|service unavailable|gateway time-?out|internal server error)", re.I)
#: What Docker quotes, and paths: names of the stack's own, which say nothing about the host.
_NAMES = re.compile(r"\"[^\"]*\"|(?<![\w:/])/[^\s:]+")


def _docker_failure(text: str) -> str:
    """Docker's own words when it did not run the validation, or "" when the words are the proxy's."""
    if text.startswith("Command timed out"):
        return text
    return next((line for line in text.splitlines() if line.startswith("docker: ") or re.match(
        r"(?:failed|Cannot) (?:to )?connect to the docker |error during connect: |request returned 50\d"
        r"|\[Errno (?:11|12|23|24|28)\]", line, re.I)), "")


class ProxyFilesMixin:
    """Findings about the proxy files as the proxy reads them."""

    def _legacy_proxy_routes(self) -> Dict[str, Any]:
        """The pgAdmin routes to retire; ``kept`` when a pgAdmin behind an inactive profile still needs them."""
        files = self._maintenance_compose_files()
        inspection = proxy_cleanup.inspect_legacy_proxy_routes(".", files)
        found = [*inspection["recognized"], *inspection["unsupported"]]
        if found and self.services and "pgadmin" not in self.services:
            texts = [safe_files.read_stack_text(name) for name in files if Path(name).is_file()]
            if stack_cleanup.defines_service(texts, "pgadmin"):
                return {"recognized": [], "unsupported": [], "kept": found}
        return {**inspection, "kept": []}

    def _check_proxy_routes(self) -> Dict[str, Any]:
        inspection = self._legacy_proxy_routes()
        if inspection["kept"]:
            return _result(
                OK, "proxy-routes",
                f"The pgAdmin routes in {', '.join(inspection['kept'])} stay: the Compose files keep pgadmin behind a profile.",
            )
        if inspection["unsupported"]:
            return _result(
                FAIL,
                "proxy-routes",
                "Unrecognized pgAdmin proxy route(s): "
                + ", ".join(inspection["unsupported"])
                + ".",
                fix="Review these custom routes manually before removing pgAdmin.",
            )
        if inspection["recognized"]:
            return _result(
                WARN,
                "proxy-routes",
                "Legacy pgAdmin proxy route(s) detected: "
                + ", ".join(inspection["recognized"])
                + ".",
                fix=(
                    "Run './start.sh check --fix' to archive, validate, remove, "
                    "and reload the active proxy."
                ),
            )
        return _result(OK, "proxy-routes", "No legacy pgAdmin proxy routes detected.")

    def _check_fetch_metadata(self) -> Dict[str, Any]:
        """Does the proxy refuse what other sites' pages make a browser load in the background?"""
        name = "fetch-metadata"
        try:
            state = fetch_metadata.inspect(Path("."))
        except (OSError, UnicodeDecodeError) as exc:
            return _result(WARN, name, f"Could not read the proxy configuration: {exc}")
        if not state["files"]:
            return _result(OK, name, f"No {fetch_metadata.CADDYFILE} or {fetch_metadata.NGINX_TEMPLATE}; nothing to check.")
        missing = state["missing"]
        if missing:
            caddy = str(fetch_metadata.CADDYFILE) in missing
            nginx = str(fetch_metadata.NGINX_TEMPLATE) in missing
            steps = []
            if caddy:
                steps.append(
                    f"in {fetch_metadata.CADDYFILE}, the @cross_site_request matcher and "
                    "'respond @cross_site_request 403', after the public /media/ handler and before the private "
                    "/media/* handler"
                )
            if nginx:
                steps.append(
                    f"in {fetch_metadata.NGINX_TEMPLATE}, the $cross_site_request map and "
                    "'if ($cross_site_request) { return 403; }' in the /media/, / and /health locations"
                )
            restart = " or ".join(service for service, wanted in (("caddy", caddy), ("nginx", nginx)) if wanted)
            return _result(
                WARN,
                name,
                " and ".join(missing) + (" has" if len(missing) == 1 else " have") + " no Fetch Metadata "
                "resource isolation policy (cross_site_request), so another site's page can make a visitor's "
                "browser load this site's pages, private files and endpoints in the background (images, scripts, "
                "fetch(), form posts). CSRF tokens and SameSite cookies still stop forged changes; this is the "
                "layer that refuses such requests before they reach the app.",
                fix=f"Add the block from {fetch_metadata.DOCS} (also in a fresh 'python -m dlux startproject'): "
                + "; ".join(steps)
                + f". Then run './start.sh restart {restart}', since './start.sh' alone does not reload a changed "
                "proxy file.",
            )
        return _result(
            OK,
            name,
            "The proxy refuses requests other sites make in the background (Fetch Metadata, cross_site_request).",
        )

    _PROXY_SERVICES = ("caddy", "nginx")

    def _check_proxy_config(self) -> Optional[Dict[str, Any]]:
        """Does every proxy file the proxy mounts exist, and does the proxy accept it?

        Docker turns a missing bind source into an empty directory, so the proxy
        does not start on the next deploy. The proxy files ``check --fix`` reads
        are also validated in the proxy's own image, the way a repair validates
        what it writes: no network, nothing pulled (an image that is not here is
        not validated) and nothing created but the throwaway container.
        """
        from ..stack_cleanup import NOT_JUDGED, StackCleanupError, judge_proxy_file

        name = "proxy-config"
        with self._deployment_environment():
            config = self.compose_config_json() or {}
            environment = dict(os.environ)
        services = config.get("services") if isinstance(config.get("services"), dict) else {}
        proxies = [proxy for proxy in self._PROXY_SERVICES if isinstance(services.get(proxy), dict)]
        if not proxies:
            return None
        root = Path(".").resolve()
        kinds = {(root / relative).resolve(): kind for relative, kind in PROXY_ROUTE_FILES.items()}
        missing, checks = [], []
        for proxy in proxies:
            for volume in services[proxy].get("volumes") or []:
                if not isinstance(volume, dict) or volume.get("type") != "bind":
                    continue
                source = Path(str(volume.get("source") or ""))
                target = str(volume.get("target") or "")
                if not str(source) or not target:
                    continue
                try:
                    label = "./" + str(source.resolve().relative_to(root))
                except ValueError:
                    label = str(source)
                own = source.resolve() in kinds or any(
                    label.startswith(f"./{folder}/") for folder in (".proxy", ".nginx")
                )
                if own and not source.exists():
                    if source.resolve() == root / edge.SITES and (volume.get("bind") or {}).get("create_host_path") is not False:
                        continue
                    missing.append(f"{proxy} mounts {label} at {target}")
                elif source.is_file() and source.resolve() in kinds:
                    checks.append((proxy, source, target, kinds[source.resolve()], label))
        if missing:
            return _result(
                FAIL, name,
                "A proxy file the stack mounts does not exist: " + "; ".join(missing) + ". Docker would create an "
                "empty directory in its place, and the proxy would not start on the next deploy.",
                fix="Put the file back: Composer keeps every original it replaced under .xclude/composer-check/, and "
                "a fresh 'python -m dlux startproject' has the generated one. Then run './start.sh'.",
            )
        if getattr(self, "resident_check", False) or not checks:
            return _result(OK, name, f"Every proxy file {', '.join(proxies)} mounts is present.")
        validated, skipped, outside, unjudged = [], [], {}, {}
        for proxy, source, target, kind, label in checks:
            values = (services[proxy].get("environment") or {})

            def run(argv, keys):
                run_env = {**environment, **{key: str(values[key]) for key in keys}}
                ok, out, err = self.run_command(argv, timeout=60, env=run_env)
                return 0 if ok else 1, str(err or out or "").strip()

            try:
                code, text, hosts = judge_proxy_file(run, config, proxy, source, target, kind, pull="never")
            except StackCleanupError:
                skipped.append(label)
                continue
            if code == 0:
                validated.append(label)
                if hosts:
                    outside[label] = (proxy, hosts)
                continue
            if any(marker in text for marker in ("No such image", "Unable to find image")) or not text:
                skipped.append(label)
                continue
            reason = _docker_failure(text)
            if reason and (text.startswith("Command timed out") or _HOST_TROUBLE.search(_NAMES.sub("", reason))):
                unjudged[label] = (proxy, reason)
                continue
            if reason:
                return _result(
                    FAIL, name,
                    f"Docker cannot start {proxy} as the Compose files define it: "
                    f"{re.split('from daemon: |container init: |^docker: ', reason)[-1].rstrip('.')}. "
                    f"The next deploy would bring {proxy} down, and the site with it.",
                    fix=f"Put right what the Compose files say about {proxy} (its user, command or mounts), then run "
                    "'./start.sh check' again.",
                )
            return _result(
                FAIL, name,
                f"{proxy} rejects {label}: " + _proxy_complaint(text) + " The next deploy would bring "
                f"{proxy} down, and the site with it.",
                fix=f"Fix {_file_at_fault(text, services[proxy].get('volumes'), label)} (the originals Composer replaced are under .xclude/composer-check/), then run "
                f"'./start.sh restart {proxy}'.",
            )
        if unjudged:
            label, (proxy, reason) = next(iter(unjudged.items()))
            return _result(
                WARN, name,
                f"Docker did not finish {proxy}'s validation of {label}, so {NOT_JUDGED}: {reason.rstrip('.')}.",
                fix="Run './start.sh check' again. When it stays, look at Docker on this server (its disk, its load, "
                "its log): the next deploy needs it too.",
            )
        if outside:
            named = "; ".join(f"{label} leads to {stack_lifecycle.join(hosts)}" for label, (_proxy, hosts) in outside.items())
            proxy = next(iter(outside.values()))[0]
            return _result(
                WARN, name,
                f"{named}, outside this stack. The file is right otherwise, but {proxy} looks that name up when it "
                "starts and does not start while it finds none. Composer checks the file without a network, so it "
                "cannot tell.",
                fix=f"Nothing to do if the name is right and this server resolves it. To make {proxy} start without it, "
                "give the address in extra_hosts, or use a variable in proxy_pass with a resolver.",
            )
        message = f"Every proxy file {', '.join(proxies)} mounts is present"
        if validated:
            message += f"; {', '.join(validated)} passed the proxy's own validation"
        if skipped:
            message += f"; {', '.join(skipped)} not validated ({'its' if len(skipped) == 1 else 'their'} image is not on this host)"
        return _result(OK, name, message + ".")
