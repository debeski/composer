"""Stored files behind the proxy: who may download them, with which headers, and whether the proxy or the app sends them."""

from pathlib import Path
from typing import Any, Dict, Optional

from .. import media_migration, old_dlux, send_files
from .findings import _result, FAIL, OK, WARN


class StoredFilesMixin:
    """Findings about the /media/ routes and the files the proxy sends."""

    def _stored_files_way_out(self) -> str:
        """How this stack gets the DjangoLux the stored-files fix needs (1.15.3+).

        Named from the release data (``dlux_upgrade_path``): ``dlux update`` alone
        may refuse the newest release on an old stack schema, which is how the
        advice used to go in a circle (break-it finding #1). Worked out once per run.
        """
        cached = getattr(self, "_stored_files_way_out_cache", None)
        if cached is not None:
            return cached
        from .. import dlux_upgrade_path
        from ..stack_schema import deployment_schema

        running = self._running_dlux_version()
        if running is not None and tuple(running) >= media_migration.MEDIA_ACCESS_FLOOR:
            advice = "Run './start.sh check --fix' to make stored files private (stack schema 4)."
        else:
            if running is None:
                found = dlux_upgrade_path.Stone(None, "the running DjangoLux version is unknown")
            else:
                found = dlux_upgrade_path.find_stone(tuple(running), baked=self._baked_dlux_release())
            advice = dlux_upgrade_path.media_way_out(
                running=running, stamp=deployment_schema("."), **found._asdict(),
            )
            if not found.stone and not found.index_error and old_dlux.is_old(running) \
                    and old_dlux.runs_celery_only(".", self._maintenance_compose_files()):
                # The same steps `dlux-age` names, not a second way.
                advice = f"DjangoLux closes stored files from 1.15.3 on, and none installs here inline: {old_dlux.way_up('.')}."
        self._stored_files_way_out_cache = advice
        return advice

    def _check_media_privacy(self) -> Dict[str, Any]:
        """Stored files must not be served past the app (DjangoLux 1.15.3 security
        fix, stack schema 4); ``check --fix`` switches a generated proxy over."""
        state = media_migration.inspect(Path("."), self._maintenance_compose_files())
        exposed = sorted(name for name, kind in state["files"].items() if kind == media_migration.LEGACY)
        if exposed:
            by_hand = [name for name in exposed if name in state["old"]]
            steps = [self._stored_files_way_out()] if state["rewritable"] else []
            if by_hand:
                steps.append(media_migration.old_proxy_way_out(by_hand, self._running_dlux_version()))
            return _result(
                FAIL,
                "stored-files",
                "SECURITY: the proxy serves every /media/ file without authorization ("
                + ", ".join(exposed)
                + "), so anyone who can reach this site can download stored files by URL without signing in.",
                fix=" ".join(steps),
                manual=f"close /media/ in {', '.join(by_hand)} by hand (docs/proxy.md, stored files), then "
                "./start.sh restart nginx" if by_hand else "",
            )
        named = media_migration.describe_open(state)
        if set(state["open"]) - set(state.get("unsure") or ()):
            by_hand = media_migration.by_hand_reason(state) if set(state["open"]) & set(state["old"]) else ""
            return _result(
                FAIL,
                "stored-files",
                f"SECURITY: the proxy hands out the whole media folder without asking the app: {named}. Anyone who can "
                "reach that address can download stored files without signing in.",
                fix=f"{by_hand}." if by_hand else
                "Remove that route, or give it the access check of the /media/* route in a fresh 'python -m dlux "
                "startproject'; Composer does not change it. A folder that is public on purpose gets a route of its own, "
                "or DLUX_PUBLIC_MEDIA. Then run './start.sh restart' for the proxy.",
                manual=f"remove or protect the public route to stored files: {named}",
            )
        if state["custom"]:
            return _result(
                WARN,
                "stored-files",
                "The proxy has its own /media/ rules (" + ", ".join(state["custom"]) + "), which Composer leaves "
                "alone; make sure private stored files are not served to signed-out visitors."
                + (f" The whole folder is served at {named}, unless one of the refusals in that file covers it." if named else ""),
                fix=f"{media_migration.by_hand_reason(state)}." if set(state["custom"]) & set(state["old"]) else
                "Compare them with the /media/ blocks of DjangoLux 1.15.3's scaffold .proxy files "
                "(stack schema 4), or replace them with those blocks.",
                manual=f"compare the /media/ rules in {', '.join(state['custom'])} with a fresh 'python -m dlux "
                "startproject' (docs/check.md, stored-files)",
            )
        if state["gaps"]:
            return self._media_serving_gaps(state)
        if state["own"]:
            restart = " or ".join(sorted({"caddy" if name.endswith(("Caddyfile", ".caddy")) else "nginx" for name in state["own"]}))
            return _result(
                WARN,
                "stored-files",
                f"The proxy hands out stored files on a route Composer did not generate: {media_migration.describe_own(state)}. "
                "Without these headers an uploaded HTML or SVG file can open as a page of this site.",
                fix="Copy the headers of the /media/ routes in a fresh 'python -m dlux startproject' into that route "
                "(docs/proxy.md, how stored files are served), or use those routes in its place; Composer does not change "
                f"it. Then run './start.sh restart {restart}'. Headers that another file brings cannot be seen here.",
                manual=f"give {', '.join(state['own'])} the stored-files headers by hand (docs/proxy.md, how stored files "
                f"are served), then ./start.sh restart {restart}",
            )
        if not state["files"]:
            return _result(OK, "stored-files", "No /media/ route in the proxy config.")
        return _result(
            OK,
            "stored-files",
            "Stored files go through DjangoLux's access check (since stack schema 4) and are served so an upload "
            "never runs as this site (nosniff, sandbox, attachment).",
        )

    @staticmethod
    def _media_serving_gaps(state: Dict[str, Any]) -> Dict[str, Any]:
        """The ``stored-files`` finding for private proxy files that lack serving headers (R2-001, R2-022)."""
        gaps = state["gaps"]
        media = any(gap != media_migration.MAINTENANCE_GAP for missing in gaps.values() for gap in missing)
        named = "; ".join(
            f"{name} lacks "
            + ", ".join(gap if gap == media_migration.MAINTENANCE_GAP else f"{gap} on /media/" for gap in missing)
            for name, missing in sorted(gaps.items())
        )
        if media:
            message = (
                f"SECURITY: {named}. An uploaded HTML or SVG file is served inline, so its script runs as this site "
                "with the rights of whoever opens it."
            )
        else:
            message = f"{named}, so an inline script in a planted maintenance page would run as this site."
        manual = sorted(set(gaps) - set(state["hardenable"]))
        steps = []
        by_hand = ""
        if state["hardenable"]:
            steps.append(f"Run './start.sh check --fix' to add them to {', '.join(state['hardenable'])} (the proxy is restarted).")
        if manual:
            restart = " or ".join(sorted({"caddy" if entry.endswith("Caddyfile") else "nginx" for entry in manual}))
            steps.append(
                f"Add them to {', '.join(manual)} by hand from a fresh 'python -m dlux startproject': the "
                "dlux_media_headers snippet and its import in both /media/ routes (Caddy), or the $dlux_media_csp and "
                "$dlux_media_disposition maps and their add_header lines in every /media/ location (nginx), and the "
                f"maintenance page's Content-Security-Policy; then './start.sh restart {restart}'."
            )
            by_hand = (
                f"add the stored-files headers to {', '.join(manual)} by hand (docs/check.md, stored-files), "
                f"then ./start.sh restart {restart}"
            )
        return _result(FAIL if media else WARN, "stored-files", message, fix=" ".join(steps), manual=by_hand)

    def _check_send_files(self) -> Optional[Dict[str, Any]]:
        """Does the proxy send approved files, or does each download hold one of the app's threads? None before
        DjangoLux 1.19, and without a proxy file."""
        state = send_files.inspect(Path("."))
        ready, custom = state[send_files.READY], state[send_files.CUSTOM]
        misplaced = ", ".join(sorted(state[send_files.MISPLACED]))
        if misplaced:
            return _result(
                FAIL, "send-files",
                f"SECURITY: {misplaced} lets a service other than the app name the stored files Caddy sends "
                f"({send_files.HEADER} is set on a route that does not lead to {send_files.APP_SERVICE}), so that "
                "service can hand out any of them.",
                fix=f"In {misplaced}, make that route a plain reverse_proxy line again and keep the {send_files.ROUTE} "
                f"part on the route to {send_files.APP_SERVICE} only, as in a fresh 'python -m dlux startproject'; "
                "then run './start.sh restart caddy'.",
                manual=f"move the {send_files.HEADER} route in {misplaced} to the app's own route, then "
                "./start.sh restart caddy",
            )
        if not any(state.values()) or not self._stack_on_dlux(send_files.FLOOR):
            return None
        if not ready and not custom:
            return _result(OK, "send-files", "The proxy sends the stored files DjangoLux approves (stack schema 6).")
        files = ", ".join(sorted(ready + custom))
        message = (
            f"The app sends every download itself ({files}), and each one holds one of its few threads until it "
            "ends: a handful of slow downloads can stop the site."
        )
        if not custom:
            return _result(
                WARN, "send-files", message,
                fix="Run './start.sh check --fix' to let the proxy send them (stack schema 6; the proxy is recreated).",
            )
        named = ", ".join(sorted(custom))
        restart = " or ".join(
            service for service, name in (("caddy", "Caddyfile"), ("nginx", "default.conf.template"))
            if any(entry.endswith(name) for entry in custom)
        )
        return _result(
            WARN, "send-files", message,
            fix=f"Composer does not recognize the route to the app in {named}. Copy it from a fresh 'python -m dlux "
            f"startproject' ({send_files.HEADER} and {send_files.ROUTE}), run './start.sh restart {restart}', then "
            "'./start.sh check --fix' to bring the schema stamps to 6.",
            manual=f"add the {send_files.HEADER} route to {named} by hand (docs/check.md, send-files), "
            f"then ./start.sh restart {restart}",
        )
