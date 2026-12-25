"""Can the user the app image runs as use the data its services mount? The app-permissions finding and its repair."""

from typing import Any, Dict, Optional

from .. import app_permissions
from .findings import _result, FAIL, OK, WARN


class AppDataAccessMixin:
    """The app-permissions finding and repair."""

    def _check_app_permissions(self, deep: bool = False) -> Optional[Dict[str, Any]]:
        """Can the uid the app image runs as use the data its services mount?

        DjangoLux images run as uid 10001 with group 0 and reach data a root
        image wrote through group bits. While the image still runs as root this
        reports whether the data is ready for that move (WARN, fixable at any
        time: root ignores the bits); once it runs as a non-root uid, data it
        cannot use is a FAIL, because DjangoLux refuses to start on it.
        """
        name = "app-permissions"
        self._app_permissions_state = None
        config = self.compose_config_json()
        image = app_permissions.app_image(config or {})
        if not config or not image:
            return None
        kind, uid, gid = app_permissions.image_identity(self.run_command, image)
        if kind == "named":
            return _result(
                WARN, name,
                f"{image} runs as a named user, so Composer cannot tell which uid needs access to its data.",
                fix="Use a numeric USER uid:gid in the Dockerfile (DjangoLux images use 10001:0).",
            )
        unknown = kind == "unknown"
        as_root = kind == "root" or unknown
        if as_root:
            uid, gid = app_permissions.APP_UID, app_permissions.APP_GID
        try:
            summary = app_permissions.run(
                self, "scan", uid=uid, gid=gid, depth=None if deep else app_permissions.QUICK_DEPTH
            )
        except app_permissions.PermissionsError as exc:
            return _result(WARN, name, f"Could not check the app's data: {exc}")
        wrong = app_permissions.totals(summary)["wrong"]
        missing = [] if as_root else summary["missing"]
        self._app_permissions_state = {"uid": uid, "gid": gid, "wrong": wrong, "missing": missing}
        scope = "" if deep else " (top two levels; --deep checks every entry)"
        who = f"uid {uid} (gid {gid})"
        example = app_permissions.examples(summary)
        detail = f", e.g. {example}" if example else ""
        if missing:
            detail += f"; missing: {', '.join(missing)}"
        count = wrong + len(missing)
        entries = f"{count} entr{'y' if count == 1 else 'ies'}"
        fix = (
            "./start.sh check --fix adds the group bits the app needs (only modes change; nothing is moved "
            "or rewritten; the previous root image keeps working)."
        )
        if unknown:
            subject = f"Composer cannot read which user {image} runs as (the image is not on this host)."
            if not count:
                return _result(OK, name, f"{subject} The data is ready for {who}{scope}.")
            return _result(
                WARN, name,
                f"{subject} Before an image running as {who} can use its data, {entries} need group "
                f"access{scope}{detail}. './start.sh' grants it before the first start when the image runs as "
                "a non-root uid.",
                fix=fix,
            )
        if as_root:
            if not count:
                return _result(OK, name, f"The app image runs as root; its data is also ready for {who}{scope}.")
            return _result(
                WARN, name,
                f"The app image runs as root. Before an image running as {who} can use its data, {entries} "
                f"need group access{scope}{detail}.",
                fix=fix,
            )
        if not count:
            return _result(OK, name, f"The app runs as {who} and can use its data{scope}.")
        services = app_permissions.app_services(config)
        if services and set(app_permissions.missing_app_containers(self, config)) == set(services):
            # No app container yet: './start.sh' creates them and grants this data before
            # the first start (app_permissions.ensure_for_image). A volume a proxy repair
            # created meanwhile is still empty and Docker's 0755 is expected here.
            return _result(
                OK, name,
                f"The app has not started here yet: './start.sh' gives {who} the {entries} it needs before the "
                f"first start{scope}{detail}.",
            )
        return _result(
            FAIL, name,
            f"The app runs as {who} but cannot use {entries} of its data{scope}{detail}. "
            "DjangoLux refuses to start until it can.",
            fix=fix,
        )

    def _fix_app_permissions(self, state: Dict[str, Any]) -> Dict[str, Any]:
        """Grant the app its data; then start again what stopped on the refusal.

        An empty named volume gets ``app_permissions.KEEP_NAME`` only once every
        app container exists, so Docker has filled it from the image first.
        """
        config = self.compose_config_json() or {}
        keep = bool(config) and not app_permissions.missing_app_containers(self, config)
        try:
            summary = app_permissions.run(self, "apply", uid=state["uid"], gid=state["gid"], keep_empty=keep)
        except app_permissions.PermissionsError as exc:
            return _result(FAIL, "fix:app-permissions", str(exc))
        counts = app_permissions.totals(summary)
        if counts["errors"]:
            text = app_permissions.refusal(
                summary, state["uid"], state["gid"], "run ./start.sh check --fix again",
            )
            if counts["changed"]:
                text += f" The other {counts['changed']} entries were granted"
                text += f" (manifest {summary['manifest']})." if summary.get("manifest") else "."
            commands = app_permissions.host_commands(summary, state["gid"])
            entry = _result(FAIL, "fix:app-permissions", text)
            if commands:
                entry["manual"] = "on the host: " + "; ".join(commands)
            return entry
        detail = (
            f"Granted uid {state['uid']} (gid {state['gid']}) group access to {counts['changed']} "
            f"entr{'y' if counts['changed'] == 1 else 'ies'}"
        )
        if summary.get("manifest"):
            detail += f". Manifest (for './start.sh app-permissions revert'): {summary['manifest']}"
        if counts["kept"]:
            detail += (
                f". Added {app_permissions.KEEP_NAME} to {counts['kept']} empty volume(s), so Docker does not "
                "reset their root when it creates a container"
            )
        if counts["hardlinks"]:
            detail += f". {counts['hardlinks']} multiply-linked file(s) were left unchanged"
        if counts["changed"] and state["uid"]:
            restarted = app_permissions.restart_refused(self, config, exited=True)
            if restarted:
                detail += f". Restarted {', '.join(restarted)}, which had stopped on the refusal"
                self._note_restarted(restarted)
        return _result(OK, "fix:app-permissions", detail + ".")
