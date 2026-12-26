"""What an update leaves behind on an old or half-updated stack: a site that stays closed, and a DjangoLux its Updates card cannot bring up to date."""

from typing import Any, Dict, Optional

from .. import old_dlux, versions
from ..agent_installer import version_text
from .findings import _result, FAIL, OK, WARN

#: DjangoLux lowers its flag seconds after Composer's answer; an update that waits is given up after an hour.
SETTLED = 300
GIVEN_UP = 3600


class UpdateLeftoversMixin:
    """Findings from the runtime volume about updates that ended or can no longer happen."""

    def _volume_state(self, fresh: bool = False) -> Dict[str, Any]:
        """What ``runtime_state`` read from the runtime volume, once per run unless ``fresh``: each read is a container."""
        if fresh or getattr(self, "_volume_state_cache", None) is None:
            self._volume_state_cache = self.runtime_state(self.runtime_volume())
        return self._volume_state_cache

    def _check_site_closed(self, fresh: bool = False) -> Optional[Dict[str, Any]]:
        """Is the maintenance flag up although no update runs? The proxy then answers every visitor with its page.

        DjangoLux raises the flag for an update and its task service (``worker``, ``celery``
        before 1.16) lowers it. Where that service cannot run, nothing ever does.
        """
        state = self._volume_state(fresh).get("update") or {}
        flag = state.get("flag")
        if flag is None:
            return None
        waiting = state.get("waiting")
        if state.get("quiet", GIVEN_UP) < SETTLED or (waiting is not None and waiting < GIVEN_UP):
            return _result(OK, "site-closed", "An update is running: visitors get the maintenance page until it ends.")
        message = (
            f"The site is closed: every visitor gets the maintenance page{_since(flag)}, and no update is "
            "running. DjangoLux raised its maintenance flag for an update that never finished"
        )
        if old_dlux.runs_celery_only(".", self._maintenance_compose_files()) and self._stack_on_dlux(old_dlux.FLOOR):
            return _result(
                FAIL, "site-closed",
                f"{message}: the new image runs its tasks in a worker service, and this stack has none.",
                fix="Run './start.sh check --fix' to add worker, then './start.sh': worker finishes the update and opens "
                "the site.",
                manual="./start.sh, then ./start.sh check",
            )
        service = "worker" if "worker" in set(self.services) else "celery"
        return _result(
            FAIL, "site-closed", f"{message}, and {service} lowers it.",
            fix=f"Run './start.sh' so that {service} runs. If the site stays closed, run './start.sh restart {service}' and "
            f"read './start.sh logs {service}'.",
            manual=f"./start.sh, then ./start.sh restart {service}",
        )

    def _check_old_dlux(self) -> Optional[Dict[str, Any]]:
        """Does the stack run a DjangoLux its Updates card cannot bring to a current release?"""
        running = self._running_dlux_version()
        if not old_dlux.is_old(running):
            return None
        newest = str((self._volume_state().get("update") or {}).get("newest") or "")
        parsed = versions.try_parse(newest)
        known = f" The newest release is {newest}." if parsed is not None and parsed.release > tuple(running) else ""
        way = old_dlux.way_up(".")
        return _result(
            WARN, "dlux-age",
            f"This stack runs DjangoLux {version_text(running)}, from before 1.16.{known} Its Updates card can no longer "
            "bring it up to date: current releases need stack files it does not have, and the image update there is "
            "refused for the same reason. One jump to a current image works.",
            fix=f"{way[0].upper()}{way[1:]}.", manual=way,
        )


def _since(seconds: int) -> str:
    return f", for {_spell(seconds)} now" if seconds >= 0 else ""


def _spell(seconds: int) -> str:
    if seconds < 7200:
        return f"{max(1, seconds // 60)} minutes"
    return f"{seconds // 3600} hours" if seconds < 172800 else f"{seconds // 86400} days"
