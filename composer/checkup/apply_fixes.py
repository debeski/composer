"""Confirms the plan and applies its repairs, in their fixed order."""

from pathlib import Path
from typing import Any, Dict, List

from .. import (
    confirmation, dlux_key_env, edge, front_proxy, maintenance_migration, maintenance_page, media_migration,
    orphan_containers, redis_persistence, relay_env, send_files, signin_env, stack_layout, stack_lifecycle, stack_owner,
    worker_migration, wrappers,
)
from ..agent_installer import version_text
from ..proxy_cleanup import PROXY_ROUTE_FILES
from .findings import _result, _stopped, FAIL, OK, WARN


class ApplyFixesMixin:
    def _read_only_stack_files(self, extra=()) -> List[Path]:
        """The Compose files (and ``extra``) this process cannot write; a repair that writes them is held."""
        from ..stack_schema import read_only_files

        files = [Path(name) for name in dict.fromkeys([*self._maintenance_compose_files(), *extra]) if Path(name).is_file()]
        return read_only_files(files)

    @staticmethod
    def _read_only_stack_files_only(names) -> List[Path]:
        from ..stack_schema import read_only_files

        return read_only_files([Path(name) for name in names if Path(name).is_file()])

    def _maybe_fix(self, args, results: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
        plan = self._fix_plan(args, results)
        fixes = plan["fixes"]
        if plan["refused"] or not plan["pending"]:
            return fixes
        try:
            return self._apply_fixes(args, results, plan)
        except OSError as exc:
            # Nothing is recreated on files a stopped run left halfway through its list.
            self._fix_confirmed = False
            return [*fixes, _stopped(exc)]

    def _apply_fixes(self, args, results: List[Dict[str, Any]], plan: Dict[str, Any]) -> List[Dict[str, Any]]:
        fixes = plan["fixes"]
        legacy = plan["legacy"]
        needs_hardening = plan["needs_hardening"]
        needs_agent_block_migration = plan["needs_agent_block_migration"]
        needs_updater_migration = plan["needs_updater_migration"]
        needs_install = plan["needs_install"]
        init_host = plan["init_host"]
        needs_init_containers = plan["needs_init_containers"]
        needs_dev_override_migration = plan["needs_dev_override_migration"]
        dev_override_file = plan["dev_override_file"]
        base_compose_file = plan["base_compose_file"]
        needs_post_start_migration = plan["needs_post_start_migration"]
        needs_restart_labels = plan["needs_restart_labels"]
        needs_worker = plan["needs_worker"]
        retire_celery = plan["retire_celery"]
        stale_wrappers = plan["stale_wrappers"]
        maintenance_legacy = plan["maintenance_legacy"]
        maintenance_unpublished = plan["maintenance_unpublished"]
        obsolete = plan["obsolete"]
        proxy_routes = plan["proxy_routes"]
        media_exposed = plan["media_exposed"]
        media_headers = plan.get("media_headers") or []
        front_proxy_files = plan["front_proxy_files"]
        relay_env_files = plan["relay_env_files"]
        update_policy_files = plan["update_policy_files"]
        update_policy_services = plan.get("update_policy_services") or self._policy_reader_list()
        admin_pass_files = plan.get("admin_pass_files") or []
        celery_env_files = plan.get("celery_env_files") or []
        grant_access = plan["grant_access"]
        stamp_repair = plan["stamp_repair"]
        redis_files = plan["redis_files"]
        redis_corrupt = plan["redis_corrupt"]
        secret_writes = plan["secret_writes"]
        owner_heal = plan.get("owner_heal") or []
        orphans = plan.get("orphans") or []
        consequences = []
        if owner_heal:
            owner = stack_owner.project_owner(".")
            consequences.append(
                f"Give {stack_owner.describe(owner_heal)} back to the project folder's owner ({owner[0]}:{owner[1]}): "
                "they are owned by root. Only the owner changes; links are not followed, and a file with more than "
                "one hard link is left alone."
            )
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
        if maintenance_legacy:
            consequences.append(
                "Move the maintenance page to Composer: rewrite the proxy config to serve it from "
                "the runtime volume, drop the .proxy/maintenance.html mount, keep a customised page "
                "as .proxy/maintenance/, publish it through composer-agent and recreate the proxy."
            )
        if maintenance_unpublished:
            consequences.append("Publish the maintenance page through composer-agent.")
        if media_exposed:
            consequences.append(
                "SECURITY: make stored files private (DjangoLux stack schema 4). The proxy will serve only "
                "media/public/, branding and managed images and fonts to everyone, and ask DjangoLux before "
                "serving any other /media/ file. Uploads your site shows to signed-out visitors (product "
                "photos, for example) must first be listed in DLUX_PUBLIC_MEDIA or moved under media/public/. "
                "The proxy config is validated, archived under .xclude/composer-check/ and the proxy recreated."
            )
        if media_headers and not media_exposed:
            consequences.append(
                "SECURITY: serve stored files so an upload never runs as this site: add nosniff, a sandboxing "
                "Content-Security-Policy and Content-Disposition: attachment (raster images and PDF stay inline) to "
                "the /media/ routes, and the maintenance page's Content-Security-Policy, in "
                + ", ".join(media_headers)
                + ". The proxy config is validated, archived under .xclude/composer-check/ and the proxy recreated."
            )
        if front_proxy_files:
            consequences.append(
                "Let DLUX_FRONT_PROXY in the secrets file choose the front proxies Caddy trusts ("
                + ", ".join(front_proxy_files)
                + "). Left unset, Caddy keeps trusting every private network. The Compose and Caddy "
                "configuration is validated, the originals archived under .xclude/composer-check/ and a "
                "running caddy recreated."
            )
        if relay_env_files:
            consequences.append(
                "Share the SMTP relay's host, port, encryption and user with web and worker so DjangoLux's "
                "Email step can show them, and pass the relay its certificate settings (SMTP_RELAY_TLS_VERIFY, "
                "SMTP_RELAY_CA_FILE) (" + ", ".join(relay_env_files) + "). The password stays on "
                "smtp-relay; web only learns whether one is set. The Compose configuration is validated, the "
                "original archived under .xclude/composer-check/ and running web, worker and smtp-relay "
                "recreated."
            )
        if redis_corrupt:
            consequences.append(
                "Recover Redis from its damaged append-only file: stop redis, move the append-only files on its "
                "volume aside into aof-archive/<UTC time>/ on the same volume (kept, not deleted) with a one-off "
                "container that has no network, switch it to snapshots and recreate it. Users sign in once more."
            )
        if redis_files and not plan.get("redis_aof", True):
            consequences.append(
                f"Add --stop-writes-on-bgsave-error no to redis's command ({', '.join(redis_files)}): with a full disk Redis "
                "goes on from memory instead of refusing every write. The original is archived under "
                ".xclude/composer-check/ and redis is recreated."
            )
        elif redis_files:
            consequences.append(
                "Switch Redis from an append-only file to RDB snapshots (" + ", ".join(redis_files) + "): "
                "--appendonly no --save 60 1, its other flags kept. A hard stop can leave a half-written "
                "append-only file Redis refuses to start from; a snapshot is renamed into place only when "
                "complete. Up to about a minute of cache and sessions can be lost after a crash. The original is "
                "archived under .xclude/composer-check/ and redis is recreated."
            )
        if update_policy_files:
            consequences.append(
                f"Pass DLUX_UPDATE_POLICY from the secrets file to {stack_lifecycle.join(update_policy_services)} in "
                f"their own environment ({', '.join(update_policy_files)}), so the resident pair enforces the "
                "deployment update policy; services that share x-environment with them, such as db, are not "
                "changed. The original is archived under .xclude/composer-check/; run './start.sh' afterwards to "
                f"recreate {stack_lifecycle.join(update_policy_services)}."
            )
        if plan.get("dlux_key_files"):
            readers = stack_lifecycle.join(plan["dlux_key_services"])
            consequences.append(
                f"Pass DLUX_KEY from the secrets file to {readers} ({', '.join(plan['dlux_key_files'])}), beside "
                "DJANGO_SECRET_KEY, so they can open what DjangoLux locks with it. No other service changes. The "
                "original is archived under .xclude/composer-check/."
            )
        if plan.get("signin_env_files"):
            consequences.append(
                f"Pass the Google and Apple sign-in values to {stack_lifecycle.join(plan['signin_env_services'])} "
                f"({', '.join(plan['signin_env_files'])}), and mount Apple's key file there when it is in "
                f"{signin_env.HOST_FOLDER}/, readable by the app's user. No other service changes. The original is archived under "
                ".xclude/composer-check/."
            )
        if plan.get("https_files"):
            consequences.append(
                f"Set up Caddy for CADDY_HTTPS and CADDY_BIND as the secrets file says ({', '.join(plan['https_files'])}): "
                "its ports, and with HTTPS port 443, the certificate switch and .proxy/sites/. The Compose and Caddy "
                "configuration is validated, the originals archived under .xclude/composer-check/ and a running caddy "
                "recreated; that fails when another program holds the port."
            )
        if admin_pass_files:
            consequences.append(
                "Drop the default 'admin' from ADMIN_PASS (" + ", ".join(admin_pass_files) + "), as DjangoLux's "
                "scaffold passes it: without ADMIN_PASS in the secrets file the services then receive an empty "
                "value instead of the published password. The secrets file is not read or changed; the original "
                "is archived under .xclude/composer-check/."
            )
        if celery_env_files:
            consequences.append(
                "Remove the old scaffold's CELERY_BROKER_URL / CELERY_RESULT_BACKEND lines ("
                + ", ".join(celery_env_files) + "): no service runs Celery, and a settings file that still reads "
                "them falls back to the same values. The original is archived under .xclude/composer-check/, and "
                "the services whose environment changes are recreated."
            )
        if grant_access:
            consequences.append(
                f"Give the app (uid {grant_access['uid']}, gid {grant_access['gid']}) group access to the data "
                "its services mount: add the group read, write and search bits it needs to directories and files "
                "(the group itself changes only on entries owned by neither group 0 nor the app). Nothing is "
                "moved, renamed or rewritten, and the previous root image keeps working. Every change is listed "
                "in .xclude/composer-check/<UTC>/app-permissions/ for './start.sh app-permissions revert'."
            )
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
        if obsolete:
            consequences.append(
                "Remove Compose service definitions: "
                + ", ".join(obsolete)
                + " (named volumes and stored data are kept)."
            )
            consequences.append(
                "Stop and remove only those obsolete service containers."
            )
        if orphans:
            consequences.append(
                "Stop, set the restart policy to no, and remove the containers no Compose file defines any more: "
                + orphan_containers.describe(orphans)
                + ". 'docker rm' without -v: their volumes are kept."
            )
        if plan.get("agent_temp"):
            consequences.append(
                f"Recreate {stack_lifecycle.join(plan['agent_temp'])}, which clears the DjangoLux wheels an older "
                "Composer left in composer-agent's container."
            )
        if proxy_routes:
            consequences.append(
                "Archive, validate, and remove pgAdmin routes from: "
                + ", ".join(proxy_routes)
                + "."
            )
            consequences.append(
                "Reload the active proxy, or restart only Nginx when its live "
                "configuration is generated from a template."
            )
        if legacy:
            consequences.extend(
                [
                    "Migrate composer-updater to the hardened topology: composer-agent and "
                    "composer-executor (sole Docker authority). The docker-socket-proxy "
                    "container is removed.",
                ]
            )
        if needs_init_containers:
            consequences.append(
                "Retire the dlux-updater service: its runtime reconcile and migrations "
                f"become Compose init containers (pre_start) on {init_host}, its depends_on "
                f"edges are removed, {init_host} gains write access to the runtime volume and "
                "staticfiles, and web's org.dlux.post-start migrator hook is dropped "
                "(it would now be a second, redundant run). The dlux_runtime volume and "
                "its releases are kept."
            )
        if needs_dev_override_migration:
            consequences.append(
                "Normalize compose.dev.yml for the init-container topology: remove the "
                "development dlux-updater override, keep the dlux_runtime mount of worker "
                "and celery read-write, and disable inline updates in dev containers."
            )
        if needs_worker == "add":
            consequences.append(
                "Add DjangoLux's task worker (stack schema 5): copy celery, with its mounts and "
                "environment, to a new 'worker' service that runs 'manage.py dlux_worker', and "
                "move the init containers (dlux_reconcile, migrator) and DLUX_BOOT_GATE=apply "
                "to it. celery stays for the project's own tasks. Add worker to "
                "COMPOSER_AGENT_RESTART_SERVICES, mirror a compose.dev.yml celery override in "
                "development, and restamp schema 4 files to 5. The next deploy starts worker."
            )
        elif needs_worker:
            consequences.append(
                "Finish stack schema 5: mirror the compose.dev.yml celery override for worker "
                "in development, and bring the stack's schema stamps to 5."
            )
        if retire_celery:
            consequences.append(
                f"Remove celery: {self._celery_unusable()} worker runs DjangoLux's tasks. Its service block "
                "(and a compose.dev.yml override) leaves the Compose files and COMPOSER_AGENT_RESTART_SERVICES, "
                "its container is stopped and removed, and volumes are kept. The configuration is validated "
                "first and the originals archived under .xclude/composer-check/; restoring them brings celery back."
            )
        if plan.get("send_files"):
            consequences.append(
                f"Let the proxy send the stored files DjangoLux approves ({', '.join(plan['send_files'])}; stack "
                "schema 6), so a slow download no longer holds one of the app's few threads. Who may open a file does "
                "not change. The proxy config is validated, archived under .xclude/composer-check/ and the proxy "
                "recreated."
            )
        if stamp_repair["files"]:
            consequences.append(
                f"Restamp {', '.join(stamp_repair['files'])} to stack schema {stamp_repair['schema']}, the schema "
                "the stack's files follow: their own stamps disagree (a restamp changed only some of them), and "
                "DjangoLux reads DLUX_STACK_SCHEMA. Only the stamps change; the secrets file is replaced by a new copy "
                "renamed over it (0600, same owner) and not copied to the archive."
            )
        if needs_install:
            consequences.append(
                "Install the Composer services this stack is missing (composer-executor, "
                "composer-agent) plus their volumes and the docker_proxy "
                "network. DjangoLux 1.8.0 hands inline updates to Composer, so without them "
                "this deployment has no update path."
            )
        if needs_hardening:
            consequences.extend(
                [
                    "Harden composer-agent into the executor topology: add composer-executor "
                    "(sole Docker authority) and remove docker-socket-proxy, its container "
                    "included.",
                ]
            )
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
        if needs_updater_migration:
            consequences.append(
                "Normalize DjangoLux runtime wiring: replace local tools.dlux_runtime_supervisor "
                "commands with python -m dlux.updater.supervisor, replace local tools.smtp_relay "
                "commands with python -m dlux.smtp_relay, remove generated local tools/ bind "
                "mounts, and add the dlux-updater pre-migration dlux_reconcile guard when that "
                "service still exists."
            )
        if needs_post_start_migration:
            consequences.append(
                "Replace the native Compose post_start hook with the org.dlux.post-start "
                "label composer reads, so Compose stops running an unflagged second copy "
                "alongside composer's own flagged run."
            )
        if needs_restart_labels:
            consequences.append(
                "Add missing org.dlux.restart labels to generated DLUX stack services so "
                "Composer can classify safe versus protected restart targets from the "
                "Compose file."
            )
        consequences.extend(
            [
                "Validate the candidate with docker compose config before replacement.",
                "Preserve original deployment files under .xclude/.",
            ]
        )
        consequences.extend(self._lifecycle_consequences(plan, args))
        if not confirmation.confirm(
            "composer check --fix will apply safe stack migrations",
            consequences,
            assume_yes=getattr(args, "yes", False),
        ):
            fixes.append(_result(WARN, "fix", "Changes declined."))
            return fixes
        self._fix_confirmed = True
        if getattr(self, "_capture_lifecycle", False):
            # After the answer, before the first write: what the stack runs now.
            self._fix_baseline = self._lifecycle_baseline()
        if owner_heal:
            # First, so every repair below writes into files the folder's owner holds.
            fixes.append(self._heal_stack_owners(owner_heal))
        if secret_writes:
            # The front-proxy repair validates Caddy with the value chosen.
            fixes.append(self._write_operator_choices(secret_writes))
        if orphans:
            fixes.append(self._remove_orphan_containers(orphans))
        if plan.get("agent_temp"):
            forced = getattr(self, "_fix_force_recreate", None) or set()
            self._fix_force_recreate = forced | set(plan["agent_temp"])

        # Hold these together before any of them validates or archives: a read-only
        # file would stop their in-place write part way through the run.
        compose_repairs = [name for name, wanted in (
            ("obsolete-stack", obsolete), ("dlux-init-containers", needs_init_containers),
            ("dev-compose", needs_dev_override_migration), ("install-composer", needs_install),
            ("agent-enable", legacy), ("executor-enable", needs_hardening),
            ("resident-block", needs_agent_block_migration), ("dlux-updater-runtime", needs_updater_migration),
            ("post-start-label", needs_post_start_migration), ("restart-labels", needs_restart_labels),
            ("maintenance-page", maintenance_legacy),
        ) if wanted]
        proxy_repairs = [name for name, wanted in (
            ("proxy-routes", proxy_routes), ("maintenance-page", maintenance_legacy),
        ) if wanted]
        read_only = self._read_only_stack_files() if compose_repairs else []
        proxy_read_only = self._read_only_stack_files_only(
            [str(path) for path in PROXY_ROUTE_FILES]
        ) if proxy_repairs else []
        if read_only or proxy_read_only:
            from ..stack_schema import read_only_message

            held = list(dict.fromkeys((compose_repairs if read_only else []) + (proxy_repairs if proxy_read_only else [])))
            fixes.append(_result(
                FAIL, "fix:read-only-files",
                read_only_message(".", [*read_only, *proxy_read_only]) + f" Held: {', '.join(held)}.",
            ))
            if read_only:
                obsolete, needs_init_containers, needs_dev_override_migration, needs_install = [], False, False, False
                legacy = needs_hardening = needs_agent_block_migration = needs_updater_migration = False
                needs_post_start_migration = needs_restart_labels = maintenance_legacy = False
            if proxy_read_only:
                proxy_routes, maintenance_legacy = [], False

        if stale_wrappers:
            from ..stack_cleanup import _archive_root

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

        if (maintenance_legacy or maintenance_unpublished) and not self._agent_running():
            fixes.append(_result(
                WARN, "fix:maintenance-page",
                "composer-agent is not running, so it cannot publish the maintenance page now"
                + (" and the proxy was not moved over to it" if maintenance_legacy else "")
                + ". Run './start.sh'"
                + (", then './start.sh check --fix' to move the proxy to the published page." if maintenance_legacy
                   else ": composer-agent publishes the page when it starts."),
            ))
        elif maintenance_legacy:
            from ..stack_cleanup import StackCleanupError
            from ..versions import at_least

            agent_version = self._resident_agent_version()
            if not agent_version or not at_least(agent_version, self.MAINTENANCE_AGENT_FLOOR):
                fixes.append(
                    _result(
                        FAIL,
                        "fix:maintenance-page",
                        f"composer-agent is {agent_version or 'not running'}; publishing the maintenance page "
                        f"needs {self.MAINTENANCE_AGENT_FLOOR}+. Run './start.sh agent update', then "
                        "'./start.sh check --fix' again.",
                    )
                )
            else:
                try:
                    outcome = maintenance_migration.migrate(
                        ".",
                        self._maintenance_compose_files(),
                        environment=self.build_compose_env(),
                    )
                    detail = f"Migrated {', '.join(outcome['files'])}"
                    if outcome["override"]:
                        detail += f"; kept the customised page as {outcome['override']}"
                    if outcome["recreated"]:
                        detail += f"; recreated {', '.join(outcome['recreated'])}"
                        self._note_recreated(outcome["recreated"])
                    fixes.append(_result(OK, "fix:maintenance-page", f"{detail}. Backup: {outcome['backup_root']}"))
                except (OSError, StackCleanupError) as exc:
                    fixes.append(_result(FAIL, "fix:maintenance-page", str(exc)))
        elif maintenance_unpublished:
            from ..stack_cleanup import StackCleanupError

            try:
                project_page = maintenance_migration.publish_through_agent(
                    Path(".").resolve(),
                    [Path(c).resolve() for c in self._maintenance_compose_files()],
                    self.build_compose_env(),
                )
                fixes.append(
                    _result(
                        OK,
                        "fix:maintenance-page",
                        f"Published the project page from {maintenance_page.OVERRIDE}/." if project_page
                        else "Published the maintenance page.",
                    )
                )
            except StackCleanupError as exc:
                fixes.append(_result(FAIL, "fix:maintenance-page", str(exc)))

        if media_exposed or media_headers:
            from ..stack_cleanup import StackCleanupError

            running = self._running_dlux_version() if media_exposed else None
            if media_exposed and (running is None or tuple(running) < media_migration.MEDIA_ACCESS_FLOOR):
                fixes.append(
                    _result(
                        FAIL,
                        "fix:stored-files",
                        f"DjangoLux {version_text(running) if running else 'version unknown'} has no "
                        "media access check, so switching the proxy now would refuse every private file. "
                        + self._stored_files_way_out(),
                    )
                )
            else:
                try:
                    outcome = media_migration.migrate(
                        ".", self._maintenance_compose_files(), environment=self.build_compose_env()
                    )
                    detail = (
                        f"Made stored files private: {', '.join(outcome['files'])}" if media_exposed
                        else f"Added the stored-file serving headers: {', '.join(outcome['files'])}"
                    )
                    if outcome["recreated"]:
                        detail += f"; recreated {', '.join(outcome['recreated'])}"
                        self._note_recreated(outcome["recreated"])
                    fixes.append(_result(OK, "fix:stored-files", f"{detail}. Backup: {outcome['backup_root']}"))
                except (OSError, StackCleanupError) as exc:
                    fixes.append(_result(FAIL, "fix:stored-files", str(exc)))

        if front_proxy_files:
            from ..stack_cleanup import StackCleanupError

            try:
                outcome = front_proxy.migrate(
                    ".", self._maintenance_compose_files(), environment=self._compose_env_with_secrets()
                )
                detail = f"Caddy reads its trusted front proxies from DLUX_FRONT_PROXY: {', '.join(outcome['files'])}"
                if outcome["recreated"]:
                    detail += f"; recreated {', '.join(outcome['recreated'])}"
                    self._note_recreated(outcome["recreated"])
                if outcome["notes"]:
                    detail += ". " + " ".join(outcome["notes"])
                fixes.append(_result(OK, "fix:front-proxy", f"{detail}. Backup: {outcome['backup_root']}"))
            except (OSError, StackCleanupError) as exc:
                fixes.append(_result(FAIL, "fix:front-proxy", str(exc)))

        if update_policy_files:
            from .. import update_policy_env
            from ..stack_cleanup import StackCleanupError

            try:
                outcome = update_policy_env.migrate(
                    ".", self._maintenance_compose_files(), environment=self._compose_env_with_secrets())
                if outcome["applied"]:
                    fixes.append(_result(
                        OK, "fix:update-policy",
                        f"{stack_lifecycle.join(outcome['services'])} read DLUX_UPDATE_POLICY: "
                        + ", ".join(outcome["files"])
                        + ". Backup: " + outcome["backup_root"],
                    ))
            except (OSError, ValueError, StackCleanupError) as exc:
                fixes.append(_result(FAIL, "fix:update-policy", str(exc)))

        if plan.get("dlux_key_files"):
            from ..stack_cleanup import StackCleanupError

            try:
                outcome = dlux_key_env.migrate(
                    ".", self._maintenance_compose_files(), environment=self._compose_env_with_secrets())
                if outcome["applied"]:
                    fixes.append(_result(
                        OK, "fix:dlux-key",
                        f"{stack_lifecycle.join(outcome['services'])} receive DLUX_KEY: "
                        + ", ".join(outcome["files"]) + ". Backup: " + outcome["backup_root"],
                    ))
            except (OSError, ValueError, StackCleanupError) as exc:
                fixes.append(_result(FAIL, "fix:dlux-key", str(exc)))

        if plan.get("signin_env_files"):
            from ..stack_cleanup import StackCleanupError

            try:
                outcome = signin_env.migrate(
                    ".", self._maintenance_compose_files(), self._compose_env_with_secrets())
                if outcome["applied"]:
                    fixes.append(_result(
                        OK, "fix:signin-env",
                        f"{stack_lifecycle.join(outcome['services'])} receive the sign-in values: "
                        + ", ".join(outcome["files"]) + ". Backup: " + outcome["backup_root"],
                    ))
            except (OSError, ValueError, StackCleanupError) as exc:
                fixes.append(_result(FAIL, "fix:signin-env", str(exc)))

        if admin_pass_files:
            from .. import admin_pass_env
            from ..stack_cleanup import StackCleanupError

            try:
                outcome = admin_pass_env.migrate(
                    ".", self._maintenance_compose_files(), environment=self._compose_env_with_secrets())
                if outcome["applied"]:
                    fixes.append(_result(
                        OK, "fix:admin-pass-default",
                        "ADMIN_PASS is passed with no default, as DjangoLux's scaffold passes it: "
                        + ", ".join(outcome["files"]) + ". Backup: " + outcome["backup_root"],
                    ))
            except (OSError, ValueError, StackCleanupError) as exc:
                fixes.append(_result(FAIL, "fix:admin-pass-default", str(exc)))

        if celery_env_files:
            from .. import celery_env
            from ..stack_cleanup import StackCleanupError

            try:
                outcome = celery_env.migrate(
                    ".", self._maintenance_compose_files(), environment=self._compose_env_with_secrets())
                if outcome["applied"]:
                    fixes.append(_result(
                        OK, "fix:celery-env",
                        "Removed the old scaffold's CELERY_* lines no service reads: "
                        + ", ".join(outcome["files"]) + ". Backup: " + outcome["backup_root"],
                    ))
            except (OSError, ValueError, StackCleanupError) as exc:
                fixes.append(_result(
                    FAIL, "fix:celery-env", str(exc),
                    manual="remove the CELERY_BROKER_URL and CELERY_RESULT_BACKEND lines from the Compose files by "
                    "hand, then ./start.sh",
                ))

        if relay_env_files:
            from ..stack_cleanup import StackCleanupError

            try:
                outcome = relay_env.migrate(
                    ".", self._maintenance_compose_files(), environment=self._compose_env_with_secrets()
                )
                if outcome["applied"]:
                    sharing = stack_lifecycle.join(
                        name for name in ("web", "worker", "smtp-relay") if name in set(self.services)
                    ) or "The services"
                    detail = (
                        f"{sharing} share the SMTP relay's settings (password excepted): "
                        + ", ".join(outcome["files"])
                    )
                    if outcome["recreated"]:
                        detail += f"; recreated {', '.join(outcome['recreated'])}"
                        self._note_recreated(outcome["recreated"])
                    fixes.append(_result(OK, "fix:relay-env", f"{detail}. Backup: {outcome['backup_root']}"))
            except (OSError, ValueError, StackCleanupError) as exc:
                fixes.append(_result(FAIL, "fix:relay-env", str(exc)))

        if redis_corrupt:
            fixes.append(self._recover_redis_aof())
        if redis_files:
            from ..stack_cleanup import StackCleanupError

            try:
                outcome = redis_persistence.migrate(
                    ".", self._maintenance_compose_files(), environment=self._compose_env_with_secrets()
                )
                if outcome["applied"]:
                    fixes.append(_result(
                        OK, "fix:redis-persistence",
                        ("Redis keeps RDB snapshots (--appendonly no --save 60 1, its other flags kept): "
                         if plan.get("redis_aof", True) else
                         "Redis keeps taking writes when a snapshot fails (--stop-writes-on-bgsave-error no): ")
                        + ", ".join(outcome["files"]) + f". Backup: {outcome['backup_root']}",
                    ))
            except (OSError, StackCleanupError) as exc:
                fixes.append(_result(FAIL, "fix:redis-persistence", str(exc)))

        if obsolete or proxy_routes:
            from ..stack_cleanup import StackCleanupError, remove_obsolete_services

            environment = self.build_compose_env()
            for candidate in self.plaintext_env_candidates():
                try:
                    environment.update(self.parse_env_file(candidate))
                    break
                except (OSError, ValueError):
                    continue
            try:
                outcome = remove_obsolete_services(
                    ".",
                    self.active_compose_files,
                    environment=environment,
                )
                not_found = sorted(set(obsolete) - set(outcome["removed_services"]))
                if not_found:
                    raise StackCleanupError(
                        "Could not locate removable service blocks for: "
                        + ", ".join(not_found)
                    )
                changes = []
                if outcome["removed_services"]:
                    changes.append(
                        "removed "
                        + ", ".join(outcome["removed_services"])
                        + " service definitions and containers"
                    )
                if outcome["proxy_files"]:
                    changes.append(
                        "removed pgAdmin routes from "
                        + ", ".join(outcome["proxy_files"])
                    )
                if outcome["proxy_services_reloaded"]:
                    changes.append(
                        "reloaded " + ", ".join(outcome["proxy_services_reloaded"])
                    )
                if outcome["proxy_services_restarted"]:
                    changes.append(
                        "restarted " + ", ".join(outcome["proxy_services_restarted"])
                    )
                fixes.append(
                    _result(
                        OK,
                        "fix:obsolete-stack",
                        "; ".join(changes)
                        + "; post-fix checks passed. Backup: "
                        + (outcome.get("backup_root") or "n/a"),
                    )
                )
            except StackCleanupError as exc:
                fixes.append(_result(FAIL, "fix:obsolete-stack", f"Cleanup failed: {exc}"))
                return fixes

        if needs_init_containers:
            from ..agent_installer import AgentInstallError, migrate_dlux_init_containers

            try:
                outcome = migrate_dlux_init_containers(
                    ".", compose_file=args.file or "", apply=True)
                fixes.append(_result(
                    OK, "fix:dlux-init-containers",
                    f"Retired dlux-updater into Compose init containers on {init_host}. Backup: "
                    + (outcome.get("backup_root") or "n/a"),
                ))
            except AgentInstallError as exc:
                fixes.append(_result(
                    FAIL, "fix:dlux-init-containers", f"Retirement failed: {exc}"))
        if needs_dev_override_migration:
            from ..agent_installer import AgentInstallError, migrate_dlux_dev_override

            init_failed = any(
                entry["name"] == "fix:dlux-init-containers" and entry["level"] == FAIL
                for entry in fixes
            )
            if not init_failed:
                try:
                    outcome = migrate_dlux_dev_override(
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
                except AgentInstallError as exc:
                    fixes.append(_result(FAIL, "fix:dev-compose", f"Dev override migration failed: {exc}"))
        if needs_install:
            from ..agent_installer import AgentInstallError, install_composer_stack

            try:
                outcome = install_composer_stack(".", compose_file=args.file or "", apply=True)
                fixes.append(_result(
                    OK, "fix:install-composer",
                    "Installed composer-executor and composer-agent. Backup: "
                    + (outcome.get("backup_root") or "n/a"),
                ))
            except AgentInstallError as exc:
                fixes.append(_result(FAIL, "fix:install-composer", f"Install failed: {exc}"))
        if legacy:
            from ..agent_installer import AgentInstallError, enable_agent

            try:
                outcome = enable_agent(".", compose_file=args.file or "", apply=True)
                fixes.append(
                    _result(
                        OK,
                        "fix:agent-enable",
                        "Migrated composer-updater to the hardened composer-agent + "
                        "composer-executor topology. Backup: " + (outcome.get("backup_root") or "n/a"),
                    )
                )
            except AgentInstallError as exc:
                fixes.append(_result(FAIL, "fix:agent-enable", f"Migration failed: {exc}"))
        if needs_hardening:
            from ..agent_installer import AgentInstallError, enable_executor

            try:
                outcome = enable_executor(".", compose_file=args.file or "", apply=True)
                fixes.append(
                    _result(
                        OK,
                        "fix:executor-enable",
                        "Hardened composer-agent into the executor topology. Backup: "
                        + (outcome.get("backup_root") or "n/a"),
                    )
                )
            except AgentInstallError as exc:
                fixes.append(_result(FAIL, "fix:executor-enable", f"Hardening failed: {exc}"))
        if needs_agent_block_migration:
            from ..agent_installer import AgentInstallError, enable_executor

            try:
                outcome = enable_executor(".", compose_file=args.file or "", apply=True)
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
            except AgentInstallError as exc:
                fixes.append(_result(FAIL, "fix:resident-block", f"Resident block repair failed: {exc}"))
        if needs_updater_migration:
            from ..agent_installer import AgentInstallError, migrate_dlux_updater

            try:
                outcome = migrate_dlux_updater(".", compose_file=args.file or "", apply=True)
                fixes.append(
                    _result(
                        OK,
                        "fix:dlux-updater-runtime",
                        "Normalized DjangoLux runtime commands and local tools mounts. Backup: "
                        + (outcome.get("backup_root") or "n/a"),
                    )
                )
            except AgentInstallError as exc:
                fixes.append(_result(FAIL, "fix:dlux-updater-runtime", f"Updater migration failed: {exc}"))
        if needs_post_start_migration:
            from ..agent_installer import AgentInstallError, enable_post_start_label

            try:
                outcome = enable_post_start_label(".", compose_file=args.file or "", apply=True)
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
            except AgentInstallError as exc:
                fixes.append(_result(FAIL, "fix:post-start-label", f"post_start migration failed: {exc}"))
        if needs_restart_labels:
            from ..agent_installer import AgentInstallError, normalize_restart_labels

            try:
                outcome = normalize_restart_labels(".", compose_file=args.file or "", apply=True)
                if outcome.get("files"):
                    fixes.append(
                        _result(
                            OK,
                            "fix:restart-labels",
                            "Installed missing org.dlux.restart labels. Backup: "
                            + (outcome.get("backup_root") or "n/a"),
                        )
                    )
            except AgentInstallError as exc:
                fixes.append(_result(FAIL, "fix:restart-labels", f"Restart-label repair failed: {exc}"))
        if grant_access:
            fixes.append(self._fix_app_permissions(grant_access))
        elif any(entry["name"] == "fix:signin-env" and entry["level"] == OK for entry in fixes):
            # The plan was made before Apple's key file was mounted; the app must be able to read it.
            self._check_app_permissions(deep=True)
            state = self._app_permissions_state or {}
            if state.get("wrong") or state.get("missing"):
                fixes.append(self._fix_app_permissions(state))
        # Last: it builds on what the steps above made of an older layout.
        worker_entry = None
        if needs_worker:
            from ..stack_cleanup import StackCleanupError

            try:
                outcome = worker_migration.migrate(
                    ".", self._maintenance_compose_files(), environment=self.build_compose_env()
                )
                if needs_worker == "add":
                    detail = f"Added the worker service (stack schema 5): {', '.join(outcome['files'])}."
                    if getattr(self, "dev_mode", False):
                        detail += " Build and start it with './start.sh -d -b'."
                else:
                    detail = f"Brought the stack to schema 5: {', '.join(outcome['files'])}."
                if outcome["notes"]:
                    detail += " " + " ".join(outcome["notes"])
                worker_entry = _result(OK, "fix:task-worker", f"{detail} Backup: {outcome['backup_root'] or 'n/a'}")
                fixes.append(worker_entry)
            except (OSError, StackCleanupError) as exc:
                fixes.append(_result(FAIL, "fix:task-worker", str(exc)))
        if retire_celery and not any(
            entry["name"] == "fix:task-worker" and entry["level"] == FAIL for entry in fixes
        ):
            from ..stack_cleanup import StackCleanupError

            try:
                outcome = worker_migration.retire_celery(
                    ".", self._maintenance_compose_files(), environment=self.build_compose_env()
                )
                if outcome["applied"]:
                    fixes.append(_result(
                        OK, "fix:celery",
                        f"Removed celery ({', '.join(outcome['files'])}); its container is gone and worker runs "
                        f"DjangoLux's tasks. Backup: {outcome['backup_root']}",
                    ))
                    if worker_entry is not None and worker_migration.DEV_OVERRIDE in outcome["files"]:
                        # Removing celery mirrored the development override onto worker.
                        worker_entry["message"] = worker_entry["message"].replace(
                            f" {worker_migration.DEV_WAITS_NOTE}", ""
                        )
                    fixes.extend(self._finish_schema_after_celery())
            except (OSError, StackCleanupError) as exc:
                fixes.append(_result(FAIL, "fix:celery", str(exc)))
        if plan.get("https_files"):
            from ..stack_cleanup import StackCleanupError

            try:
                # After front-proxy, which brings the global block to the form this step knows.
                outcome = edge.migrate(".", self._maintenance_compose_files(), self._compose_env_with_secrets())
                if outcome["applied"]:
                    detail = f"Caddy follows CADDY_HTTPS and CADDY_BIND: {', '.join(outcome['files'])}"
                    if outcome["recreated"]:
                        detail += f"; recreated {', '.join(outcome['recreated'])}"
                        self._note_recreated(outcome["recreated"])
                    fixes.append(_result(OK, "fix:https", f"{detail}. Backup: {outcome['backup_root']}"))
            except (OSError, ValueError, StackCleanupError) as exc:
                fixes.append(_result(FAIL, "fix:https", str(exc)))
        if plan.get("send_files"):
            from ..stack_cleanup import StackCleanupError

            try:
                # Last schema step: it reads the layout the steps above left.
                outcome = send_files.migrate(
                    ".", self._maintenance_compose_files(), environment=self.build_compose_env()
                )
                if outcome["applied"]:
                    detail = f"The proxy sends the stored files DjangoLux approves: {', '.join(outcome['files'])}"
                    if outcome["recreated"]:
                        detail += f"; recreated {', '.join(outcome['recreated'])}"
                        self._note_recreated(outcome["recreated"])
                    fixes.append(_result(OK, "fix:send-files", f"{detail}. Backup: {outcome['backup_root']}"))
            except (OSError, StackCleanupError) as exc:
                fixes.append(_result(FAIL, "fix:send-files", str(exc)))
        # After every step that restamps: it re-reads the files they left.
        if stamp_repair["files"]:
            from ..stack_cleanup import StackCleanupError

            try:
                outcome = stack_layout.repair(
                    ".", self._maintenance_compose_files(), environment=self.build_compose_env()
                )
                if outcome["applied"]:
                    detail = f"Restamped {', '.join(outcome['files'])} to stack schema {outcome['schema']}."
                    if outcome["notes"]:
                        detail += " " + " ".join(outcome["notes"])
                    fixes.append(_result(OK, "fix:stack-schema", f"{detail} Backup: {outcome['backup_root']}"))
                elif outcome["notes"]:
                    fixes.append(_result(WARN, "fix:stack-schema", " ".join(outcome["notes"])))
            except (OSError, StackCleanupError) as exc:
                fixes.append(_result(FAIL, "fix:stack-schema", str(exc)))
        return fixes

    def _finish_schema_after_celery(self) -> List[Dict[str, Any]]:
        """Restamp what the celery removal made ready for schema 5 (``compose.dev.yml``), in the same run.

        The schema step stamps a development override only once it overrides
        worker; removing celery moves that override to worker after the step ran,
        so without this the next ``check --fix`` did the restamp.
        """
        from ..stack_cleanup import StackCleanupError

        if not worker_migration.pending(".", self._maintenance_compose_files())["stamp"]:
            return []
        try:
            outcome = worker_migration.migrate(".", self._maintenance_compose_files(), environment=self.build_compose_env())
        except (OSError, StackCleanupError) as exc:
            return [_result(FAIL, "fix:stack-schema", str(exc))]
        if not outcome.get("files"):
            return []
        return [_result(
            OK, "fix:stack-schema",
            f"Brought the stack to schema 5: {', '.join(outcome['files'])}. Backup: {outcome['backup_root'] or 'n/a'}",
        )]
