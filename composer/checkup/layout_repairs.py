"""Repairs of which services the stack has and how they start: the resident pair, the init containers, the labels.

Each repair has its words for the confirmation (``_explain_``) and its work (``_apply_``) side by side:
the first is a promise about the second.
"""

from typing import Any, Dict, List

from .. import agent_installer
from .findings import _result, FAIL, OK


class LayoutRepairsMixin:
    def _explain_init_containers(self, plan: Dict[str, Any], consequences: List[str]) -> None:
        init_host = plan["init_host"]
        needs_init_containers = plan["needs_init_containers"]
        if needs_init_containers:
            consequences.append(
                "Retire the dlux-updater service: its runtime reconcile and migrations "
                f"become Compose init containers (pre_start) on {init_host}, its depends_on "
                f"edges are removed, {init_host} gains write access to the runtime volume and "
                "staticfiles, and web's org.dlux.post-start migrator hook is dropped "
                "(it would now be a second, redundant run). The dlux_runtime volume and "
                "its releases are kept."
            )

    def _apply_init_containers(self, args, plan: Dict[str, Any], fixes: List[Dict[str, Any]]) -> None:
        """dlux-updater becomes init containers."""
        init_host = plan["init_host"]
        needs_init_containers = plan["needs_init_containers"]
        if needs_init_containers:
            try:
                outcome = agent_installer.migrate_dlux_init_containers(
                    ".", compose_file=args.file or "", apply=True)
                fixes.append(_result(
                    OK, "fix:dlux-init-containers",
                    f"Retired dlux-updater into Compose init containers on {init_host}. Backup: "
                    + (outcome.get("backup_root") or "n/a"),
                ))
            except agent_installer.AgentInstallError as exc:
                fixes.append(_result(
                    FAIL, "fix:dlux-init-containers", f"Retirement failed: {exc}"))

    def _explain_dev_override(self, plan: Dict[str, Any], consequences: List[str]) -> None:
        needs_dev_override_migration = plan["needs_dev_override_migration"]
        if needs_dev_override_migration:
            consequences.append(
                "Normalize compose.dev.yml for the init-container topology: remove the "
                "development dlux-updater override, keep the dlux_runtime mount of worker "
                "and celery read-write, and disable inline updates in dev containers."
            )

    def _apply_dev_override(self, plan: Dict[str, Any], fixes: List[Dict[str, Any]]) -> None:
        """compose.dev.yml follows, unless the step before it failed."""
        needs_dev_override_migration = plan["needs_dev_override_migration"]
        dev_override_file = plan["dev_override_file"]
        base_compose_file = plan["base_compose_file"]
        if needs_dev_override_migration:
            init_failed = any(
                entry["name"] == "fix:dlux-init-containers" and entry["level"] == FAIL
                for entry in fixes
            )
            if not init_failed:
                try:
                    outcome = agent_installer.migrate_dlux_dev_override(
                        ".",
                        compose_file=dev_override_file,
                        base_file=base_compose_file or "compose.yml",
                        apply=True,
                    )
                    if outcome.get("files"):
                        fixes.append(
                            _result(
                                OK,
                                "fix:dev-compose",
                                "Normalized compose.dev.yml for the init-container topology. Backup: "
                                + (outcome.get("backup_root") or "n/a"),
                            )
                        )
                except agent_installer.AgentInstallError as exc:
                    fixes.append(_result(FAIL, "fix:dev-compose", f"Dev override migration failed: {exc}"))

    def _explain_install(self, plan: Dict[str, Any], consequences: List[str]) -> None:
        needs_install = plan["needs_install"]
        if needs_install:
            consequences.append(
                "Install the Composer services this stack is missing (composer-executor, "
                "composer-agent) plus their volumes and the docker_proxy "
                "network. DjangoLux 1.8.0 hands inline updates to Composer, so without them "
                "this deployment has no update path."
            )

    def _apply_install(self, args, plan: Dict[str, Any], fixes: List[Dict[str, Any]]) -> None:
        """A stack without Composer services gets them."""
        needs_install = plan["needs_install"]
        if needs_install:
            try:
                outcome = agent_installer.install_composer_stack(".", compose_file=args.file or "", apply=True)
                fixes.append(_result(
                    OK, "fix:install-composer",
                    "Installed composer-executor and composer-agent. Backup: "
                    + (outcome.get("backup_root") or "n/a"),
                ))
            except agent_installer.AgentInstallError as exc:
                fixes.append(_result(FAIL, "fix:install-composer", f"Install failed: {exc}"))

    def _explain_legacy_topology(self, plan: Dict[str, Any], consequences: List[str]) -> None:
        legacy = plan["legacy"]
        if legacy:
            consequences.extend(
                [
                    "Migrate composer-updater to the hardened topology: composer-agent and "
                    "composer-executor (sole Docker authority). The docker-socket-proxy "
                    "container is removed.",
                ]
            )

    def _apply_legacy_topology(self, args, plan: Dict[str, Any], fixes: List[Dict[str, Any]]) -> None:
        """composer-updater becomes the agent and executor pair."""
        legacy = plan["legacy"]
        if legacy:
            try:
                outcome = agent_installer.enable_agent(".", compose_file=args.file or "", apply=True)
                fixes.append(
                    _result(
                        OK,
                        "fix:agent-enable",
                        "Migrated composer-updater to the hardened composer-agent + "
                        "composer-executor topology. Backup: " + (outcome.get("backup_root") or "n/a"),
                    )
                )
            except agent_installer.AgentInstallError as exc:
                fixes.append(_result(FAIL, "fix:agent-enable", f"Migration failed: {exc}"))

    def _explain_hardening(self, plan: Dict[str, Any], consequences: List[str]) -> None:
        needs_hardening = plan["needs_hardening"]
        if needs_hardening:
            consequences.extend(
                [
                    "Harden composer-agent into the executor topology: add composer-executor "
                    "(sole Docker authority) and remove docker-socket-proxy, its container "
                    "included.",
                ]
            )

    def _apply_hardening(self, args, plan: Dict[str, Any], fixes: List[Dict[str, Any]]) -> None:
        """A lone composer-agent gets its executor."""
        needs_hardening = plan["needs_hardening"]
        if needs_hardening:
            try:
                outcome = agent_installer.enable_executor(".", compose_file=args.file or "", apply=True)
                fixes.append(
                    _result(
                        OK,
                        "fix:executor-enable",
                        "Hardened composer-agent into the executor topology. Backup: "
                        + (outcome.get("backup_root") or "n/a"),
                    )
                )
            except agent_installer.AgentInstallError as exc:
                fixes.append(_result(FAIL, "fix:executor-enable", f"Hardening failed: {exc}"))

    def _explain_resident_block(self, plan: Dict[str, Any], consequences: List[str]) -> None:
        needs_agent_block_migration = plan["needs_agent_block_migration"]
        if needs_agent_block_migration:
            consequences.append(
                "Normalize the generated Composer resident block: use nested "
                "agent/executor run commands; give composer-executor cap_add: "
                "DAC_OVERRIDE (replacing DAC_READ_SEARCH) so it can read the project's "
                "0600 .secrets/.env to deploy; remove docker-socket-proxy (its container, "
                "service, composer-agent's DOCKER_HOST and depends_on entry), which would let "
                "composer-agent read every container's environment; pass the private-registry login "
                "(COMPOSER_REGISTRY_USERNAME, COMPOSER_REGISTRY_PASSWORD, COMPOSER_REGISTRY_HOST) "
                "to composer-agent and composer-executor; hide .secrets/ from composer-agent, which never "
                "needs it."
            )

    def _apply_resident_block(self, args, plan: Dict[str, Any], fixes: List[Dict[str, Any]]) -> None:
        """The resident block takes its current form."""
        needs_agent_block_migration = plan["needs_agent_block_migration"]
        if needs_agent_block_migration:
            try:
                outcome = agent_installer.enable_executor(".", compose_file=args.file or "", apply=True)
                fixes.append(
                    _result(
                        OK,
                        "fix:resident-block",
                        "Normalized the Composer resident block: nested 'agent run'/'executor run' "
                        "commands, DAC_OVERRIDE as composer-executor's only added capability, no "
                        "docker-socket-proxy (its container removed), and the registry login passed to "
                        "composer-agent and composer-executor. Backup: "
                        + (outcome.get("backup_root") or "n/a"),
                    )
                )
            except agent_installer.AgentInstallError as exc:
                fixes.append(_result(FAIL, "fix:resident-block", f"Resident block repair failed: {exc}"))

    def _explain_updater_runtime(self, plan: Dict[str, Any], consequences: List[str]) -> None:
        needs_updater_migration = plan["needs_updater_migration"]
        if needs_updater_migration:
            consequences.append(
                "Normalize DjangoLux runtime wiring: replace local tools.dlux_runtime_supervisor "
                "commands with python -m dlux.updater.supervisor, replace local tools.smtp_relay "
                "commands with python -m dlux.smtp_relay, remove generated local tools/ bind "
                "mounts, and add the dlux-updater pre-migration dlux_reconcile guard when that "
                "service still exists."
            )

    def _apply_updater_runtime(self, args, plan: Dict[str, Any], fixes: List[Dict[str, Any]]) -> None:
        """DjangoLux's packaged runtime replaces the local tools/ copies."""
        needs_updater_migration = plan["needs_updater_migration"]
        if needs_updater_migration:
            try:
                outcome = agent_installer.migrate_dlux_updater(".", compose_file=args.file or "", apply=True)
                fixes.append(
                    _result(
                        OK,
                        "fix:dlux-updater-runtime",
                        "Normalized DjangoLux runtime commands and local tools mounts. Backup: "
                        + (outcome.get("backup_root") or "n/a"),
                    )
                )
            except agent_installer.AgentInstallError as exc:
                fixes.append(_result(FAIL, "fix:dlux-updater-runtime", f"Updater migration failed: {exc}"))

    def _explain_post_start_label(self, plan: Dict[str, Any], consequences: List[str]) -> None:
        needs_post_start_migration = plan["needs_post_start_migration"]
        if needs_post_start_migration:
            consequences.append(
                "Replace the native Compose post_start hook with the org.dlux.post-start "
                "label composer reads, so Compose stops running an unflagged second copy "
                "alongside composer's own flagged run."
            )

    def _apply_post_start_label(self, args, plan: Dict[str, Any], fixes: List[Dict[str, Any]]) -> None:
        """The post-start label replaces the native hook."""
        needs_post_start_migration = plan["needs_post_start_migration"]
        if needs_post_start_migration:
            try:
                outcome = agent_installer.enable_post_start_label(".", compose_file=args.file or "", apply=True)
                if outcome.get("files"):
                    fixes.append(
                        _result(
                            OK,
                            "fix:post-start-label",
                            "Installed the org.dlux.post-start label "
                            "(one migrator run per start). Backup: "
                            + (outcome.get("backup_root") or "n/a"),
                        )
                    )
            except agent_installer.AgentInstallError as exc:
                fixes.append(_result(FAIL, "fix:post-start-label", f"post_start migration failed: {exc}"))

    def _explain_restart_labels(self, plan: Dict[str, Any], consequences: List[str]) -> None:
        needs_restart_labels = plan["needs_restart_labels"]
        if needs_restart_labels:
            consequences.append(
                "Add missing org.dlux.restart labels to generated DLUX stack services so "
                "Composer can classify safe versus protected restart targets from the "
                "Compose file."
            )

    def _apply_restart_labels(self, args, plan: Dict[str, Any], fixes: List[Dict[str, Any]]) -> None:
        """Services get their restart labels."""
        needs_restart_labels = plan["needs_restart_labels"]
        if needs_restart_labels:
            try:
                outcome = agent_installer.normalize_restart_labels(".", compose_file=args.file or "", apply=True)
                if outcome.get("files"):
                    fixes.append(
                        _result(
                            OK,
                            "fix:restart-labels",
                            "Installed missing org.dlux.restart labels. Backup: "
                            + (outcome.get("backup_root") or "n/a"),
                        )
                    )
            except agent_installer.AgentInstallError as exc:
                fixes.append(_result(FAIL, "fix:restart-labels", f"Restart-label repair failed: {exc}"))
