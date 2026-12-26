"""Which services a planned run would remove and recreate, as lines for the confirmation and entries for the Operations preview."""

from typing import Any, Dict, List

from .. import guidance, orphan_containers, stack_lifecycle


class LifecycleForecastMixin:
    # Services each repair changes, for the confirmation and the Operations
    # preview. What is recreated goes by the Compose model, not by this list.
    _EDGE_PROXIES = ("caddy", "nginx", "proxy")

    def _lifecycle_expectation(self, plan: Dict[str, Any]) -> Dict[str, List[str]]:
        """``{"remove", "recreate", "resident"}``: the services a planned run removes and recreates."""
        get = plan.get
        services = set(getattr(self, "services", []) or [])
        choices = getattr(self, "_operator_choices", None) or {}
        resident_pair = {"composer-agent", "composer-executor"}
        remove = set(get("obsolete") or [])
        if get("retire_celery"):
            remove.add("celery")
        if get("legacy"):
            remove.add("composer-updater")
        if get("legacy") or get("needs_hardening") or get("needs_agent_block_migration"):
            remove.add("docker-socket-proxy")
        if get("needs_init_containers"):
            remove.add("dlux-updater")
        remove &= services
        recreate: set = set()
        if any((
            get("maintenance_legacy"), get("media_exposed"), get("send_files"), get("relay_env_files"),
            (get("stamp_repair") or {}).get("files"), get("needs_worker"),
        )):
            # Services that merge x-environment, where the schema stamp and shared settings live.
            shared = self._shared_environment_services()
        else:
            shared = set()
        if get("maintenance_legacy") or get("media_exposed") or get("send_files"):
            recreate |= set(self._EDGE_PROXIES) | shared
        if get("media_headers"):
            recreate |= set(self._EDGE_PROXIES)
        if get("front_proxy_files") or get("https_files") or "DLUX_FRONT_PROXY" in choices:
            recreate.add("caddy")
        if get("relay_env_files") or (get("stamp_repair") or {}).get("files"):
            recreate |= shared
        if get("update_policy_files"):
            # Each reader gains the line in its own environment, never in the shared block.
            added = get("update_policy_services")
            recreate |= set(self._policy_reader_list() if added is None else added)
        if "DLUX_UPDATE_POLICY" in choices:
            recreate |= self._policy_carriers(get("update_policy_services") if get("update_policy_files") else ())
        if get("dlux_key_files") or guidance.DLUX_KEY in choices:
            recreate |= set(get("dlux_key_services") or []) | self._dlux_key_carriers()
        if get("signin_env_files"):
            recreate |= set(get("signin_env_services") or [])
        if get("admin_pass_files") and (
            self.resolve_compose_value("${ADMIN_PASS:-admin}") != self.resolve_compose_value("${ADMIN_PASS:-}")
        ):
            from .. import admin_pass_env

            # The resolved value changes only when the secrets file leaves ADMIN_PASS out or empty.
            carriers = set(get("admin_pass_services") or [])
            if admin_pass_env.SHARED_BLOCK in carriers:
                carriers |= self._shared_environment_services()
            recreate |= carriers
        if get("celery_env_files"):
            recreate |= self._celery_env_carriers(get("celery_env_services") or [])
        if get("needs_init_containers"):
            recreate |= {get("init_host") or "celery", "web"}
        if get("needs_dev_override_migration"):
            recreate |= {"celery", "worker"}
        if get("needs_worker"):
            recreate |= shared
        if get("needs_worker") == "add" or get("retire_celery"):
            # Their restart list (COMPOSER_AGENT_RESTART_SERVICES) gains worker or loses celery.
            recreate |= resident_pair
        if get("needs_updater_migration"):
            recreate |= {"dlux-updater", "smtp-relay", "web", "celery", "worker"}
        if get("needs_post_start_migration"):
            recreate.add("web")
        if get("needs_restart_labels"):
            recreate |= services
        if get("legacy") or get("needs_install") or get("needs_hardening") or get("needs_agent_block_migration"):
            recreate |= resident_pair
        if get("redis_files") or get("redis_corrupt"):
            recreate.add("redis")
        recreate |= set(get("agent_temp") or [])
        known = set(services)
        if get("needs_worker") == "add":
            known.add("worker")
        if get("legacy") or get("needs_install"):
            known |= resident_pair
        recreate = (recreate & known) - remove
        return {
            "remove": sorted(remove),
            "recreate": sorted(recreate - resident_pair),
            "resident": [name for name in stack_lifecycle.RESIDENT_SERVICES if name in recreate],
        }

    def _lifecycle_consequences(self, plan: Dict[str, Any], args) -> List[str]:
        """The confirmation's lines for what the run does to the running stack."""
        from ..health_monitor import settle_seconds

        join = stack_lifecycle.join
        apply = stack_lifecycle.APPLY_COMMAND
        life = self._lifecycle_expectation(plan)
        lines = []
        if life["remove"]:
            lines.append(
                f"Stop and remove the containers of {join(life['remove'])}: their definitions leave the Compose "
                "files. Volumes are kept."
            )
        if getattr(args, "no_recreate", False):
            lines.append(
                f"--no-recreate: running services keep the definition they were created from until you run "
                f"'{apply}', which recreates the changed ones."
                + (" The proxy is restarted all the same, so that the stored files are private at once."
                   if plan.get("media_exposed") or plan.get("media_headers") else "")
            )
            return lines
        if not (life["recreate"] or life["resident"]):
            return lines
        expected = f" (expected: {join(life['recreate'])})" if life["recreate"] else ""
        lines.append(
            f"Recreate each running service whose Compose definition this run changes{expected}, with its start-up "
            f"steps, and wait until it is healthy and has stayed up {settle_seconds():g} s. A service the repairs "
            "add to a running stack is started, unless its image is not the one the stack runs: the next deploy "
            "starts it."
        )
        if life["resident"]:
            if self._resident_apply(args):
                lines.append(
                    "composer-agent and composer-executor change too; this apply runs inside them, so they are left "
                    f"for '{apply}' on the server."
                )
            else:
                lines.append("Recreate composer-executor and then composer-agent last.")
        lines.append(
            "Restart window: each recreated service is down for the seconds Docker needs to replace its container; "
            "while web is down the proxy shows the maintenance page."
        )
        return lines

    def planned_lifecycle(self, args, results: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
        """The Operations preview's entries for what an apply does to the running stack."""
        join = stack_lifecycle.join
        try:
            plan = self._fix_plan(args, results)
        except Exception as exc:  # a planning step that refuses is not a crash
            return [{"name": "recreate-services", "files": [], "diff": "",
                     "note": f"Could not plan which services an apply removes or recreates: {exc}"}]
        if plan.get("refused") or not plan.get("pending"):
            return []
        life = self._lifecycle_expectation(plan)
        entries = []
        if plan.get("orphans"):
            entries.append({
                "name": "remove-orphan-containers", "files": [], "diff": "",
                "note": "Stops, sets the restart policy to no, and removes "
                + orphan_containers.describe(plan["orphans"])
                + ": no Compose file defines their service any more. Volumes are kept.",
            })
        if life["remove"]:
            entries.append({
                "name": "remove-services", "files": [], "diff": "",
                "note": f"Stops and removes the containers of {join(life['remove'])}: their definitions leave the "
                "Compose files. Volumes are kept.",
            })
        if not (life["recreate"] or life["resident"]):
            return entries
        expected = f" (expected: {join(life['recreate'])})" if life["recreate"] else ""
        note = (
            f"Recreates each running service whose Compose definition the apply changes{expected}, with its "
            "start-up steps, and waits until it is healthy; each is down for a few seconds meanwhile."
        )
        if life["resident"]:
            note += (
                " composer-agent and composer-executor change too; the apply runs inside them, so run "
                f"'{stack_lifecycle.APPLY_COMMAND}' on the server afterwards to recreate them."
            )
        entries.append({"name": "recreate-services", "files": [], "diff": "", "note": note})
        return entries
