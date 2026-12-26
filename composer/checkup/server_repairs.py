"""Repairs of the server and the project folder: file owners, the operator's answers, leftover containers, the wrappers, the app's access to its data.

Each repair has its words for the confirmation (``_explain_``) and its work (``_apply_``) side by side:
the first is a promise about the second.
"""

from pathlib import Path
from typing import Any, Dict, List

from .. import orphan_containers, stack_lifecycle, stack_owner, wrappers
from ..stack_cleanup import _archive_root
from .findings import _result, FAIL, OK


class ServerRepairsMixin:
    def _explain_owner_heal(self, plan: Dict[str, Any], consequences: List[str]) -> None:
        owner_heal = plan.get("owner_heal") or []
        if owner_heal:
            owner = stack_owner.project_owner(".")
            consequences.append(
                f"Give {stack_owner.describe(owner_heal)} back to the project folder's owner ({owner[0]}:{owner[1]}): "
                "they are owned by root. Only the owner changes; links are not followed, and a file with more than "
                "one hard link is left alone."
            )

    def _apply_owner_heal(self, plan: Dict[str, Any], fixes: List[Dict[str, Any]]) -> None:
        """Root-owned stack files go back to the folder's owner. First, so every later step writes files the owner holds."""
        owner_heal = plan.get("owner_heal") or []
        if owner_heal:
            # First, so every repair below writes into files the folder's owner holds.
            fixes.append(self._heal_stack_owners(owner_heal))

    def _explain_secret_writes(self, plan: Dict[str, Any], consequences: List[str]) -> None:
        secret_writes = plan["secret_writes"]
        if secret_writes:
            one = len(secret_writes) == 1
            consequences.append(
                "Write " + ", ".join(
                    f"{key}={self._shown_choice(key, value)}" for key, value in secret_writes.items()
                )
                + f" to the secrets file: only {'that line changes' if one else 'those lines change'} "
                "(added at the end when missing), through a new file renamed over it (mode 0600, same owner); "
                "the file is not copied. The services that read "
                f"{'it' if one else 'them'} are recreated."
            )

    def _apply_secret_writes(self, plan: Dict[str, Any], fixes: List[Dict[str, Any]]) -> None:
        """The operator's answers go into the secrets file, before the steps that read it."""
        secret_writes = plan["secret_writes"]
        if secret_writes:
            # The front-proxy repair validates Caddy with the value chosen.
            fixes.append(self._write_operator_choices(secret_writes))

    def _explain_orphans(self, plan: Dict[str, Any], consequences: List[str]) -> None:
        orphans = plan.get("orphans") or []
        if orphans:
            consequences.append(
                "Stop, set the restart policy to no, and remove the containers no Compose file defines any more: "
                + orphan_containers.describe(orphans)
                + ". 'docker rm' without -v: their volumes are kept."
            )

    def _apply_orphans(self, plan: Dict[str, Any], fixes: List[Dict[str, Any]]) -> None:
        """Containers no Compose file defines are removed."""
        orphans = plan.get("orphans") or []
        if orphans:
            fixes.append(self._remove_orphan_containers(orphans))

    def _explain_agent_temp(self, plan: Dict[str, Any], consequences: List[str]) -> None:
        if plan.get("agent_temp"):
            consequences.append(
                f"Recreate {stack_lifecycle.join(plan['agent_temp'])}, which clears the DjangoLux wheels an older "
                "Composer left in composer-agent's container."
            )

    def _apply_agent_temp(self, plan: Dict[str, Any], fixes: List[Dict[str, Any]]) -> None:
        """The resident service with old wheels in its container is marked for a recreate."""
        if plan.get("agent_temp"):
            forced = getattr(self, "_fix_force_recreate", None) or set()
            self._fix_force_recreate = forced | set(plan["agent_temp"])

    def _explain_wrappers(self, plan: Dict[str, Any], consequences: List[str]) -> None:
        stale_wrappers = plan["stale_wrappers"]
        if stale_wrappers:
            consequences.append(
                "Replace launcher wrappers with the copies baked into this composer image: "
                + ", ".join(f"{entry['name']} ({entry['status']})" for entry in stale_wrappers)
                + "."
            )
            if any(entry["status"] == wrappers.MODIFIED for entry in stale_wrappers):
                consequences.append(
                    "One or more of those wrappers carries local edits; the current file is "
                    "archived under .xclude/ before it is replaced."
                )

    def _apply_wrappers(self, plan: Dict[str, Any], fixes: List[Dict[str, Any]]) -> None:
        """start.sh and start.ps1 are replaced with the copies this image carries."""
        stale_wrappers = plan["stale_wrappers"]
        if stale_wrappers:
            root = wrappers.baked_root()
            try:
                archive = _archive_root(Path("."))
                for entry in stale_wrappers:
                    wrappers.install_wrapper(Path("."), entry["name"], root, archive)
                fixes.append(
                    _result(
                        OK,
                        "fix:wrappers",
                        "Updated "
                        + ", ".join(entry["name"] for entry in stale_wrappers)
                        + f" to wrapper version {stale_wrappers[0]['baked_version']}. Backup: {archive}",
                    )
                )
            except OSError as exc:
                fixes.append(_result(FAIL, "fix:wrappers", f"Could not update the wrappers: {exc}"))

    def _explain_data_access(self, plan: Dict[str, Any], consequences: List[str]) -> None:
        grant_access = plan["grant_access"]
        if grant_access:
            consequences.append(
                f"Give the app (uid {grant_access['uid']}, gid {grant_access['gid']}) group access to the data "
                "its services mount: add the group read, write and search bits it needs to directories and files "
                "(the group itself changes only on entries owned by neither group 0 nor the app). Nothing is "
                "moved, renamed or rewritten, and the previous root image keeps working. Every change is listed "
                "in .xclude/composer-check/<UTC>/app-permissions/ for './start.sh app-permissions revert'."
            )

    def _apply_data_access(self, plan: Dict[str, Any], fixes: List[Dict[str, Any]]) -> None:
        """The app's user gets access to its data."""
        grant_access = plan["grant_access"]
        if grant_access:
            fixes.append(self._fix_app_permissions(grant_access))
        elif any(entry["name"] == "fix:signin-env" and entry["level"] == OK for entry in fixes):
            # The plan was made before Apple's key file was mounted; the app must be able to read it.
            self._check_app_permissions(deep=True)
            state = self._app_permissions_state or {}
            if state.get("wrong") or state.get("missing"):
                fixes.append(self._fix_app_permissions(state))
