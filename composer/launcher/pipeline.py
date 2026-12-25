"""Runs a command from start to end: routes it, then runs the deploy, restart or stop pipeline, with its exit codes and the check after a healthy deploy."""

import os
import sys
from typing import List

from .. import orphan_containers, post_check
from ..cli import (
    parse_agent_args, parse_agent_check_args, parse_args, parse_check_args, parse_enable_agent_args,
    parse_enable_executor_args, parse_executor_args, parse_watch_args,
)
from ..constants import ERROR, OK, RUNNING
from ..failure_hints import clarify_hook_lines, hook_failures
from ..pre_check import EXIT_REFUSED
from ..service_selection import parse_service_list
from ..session import install_hangup_guard
from .command_line import (
    _group_usage, _normalize_leading_global_options, _update_self_args, REMOVED_COMMANDS, stop_on_sigterm,
    TERMINAL_BOUND_COMMANDS,
)
from .project_name import project_name_conflict


def registry_hint(output: str) -> str:
    """A pointer to the registry login when a pull was refused for want of one (R2-086)."""
    lowered = (output or "").lower()
    markers = ("unauthorized", "denied", "authentication required", "no basic auth credentials")
    if not any(marker in lowered for marker in markers):
        return ""
    return (
        "\n\nThe registry refused the pull. For a private image, set COMPOSER_REGISTRY_HOST, "
        "COMPOSER_REGISTRY_USERNAME and COMPOSER_REGISTRY_PASSWORD in the secrets file "
        "(docs/private-registry.md)."
    )


class PipelineMixin:
    """Routes the command and runs its pipeline."""

    def remove_orphan_containers_on_down(self) -> List[str]:
        """Remove the project's containers no Compose file defines, after an unscoped down (E28).

        `docker compose down` removes only the services its files define, so a
        retired service's container outlived `--down`. Detection is
        `orphan_containers`' (one-off `run` containers and the resident pair are
        never counted), not Compose's `--remove-orphans`, which has neither
        exclusion. Volumes are kept (no `-v`), whatever `-v` asked of `down`.
        Returns the removed names.
        """
        found = self._find_orphan_containers()
        if not found or not found["orphans"]:
            return []
        removed, failed = orphan_containers.remove(self.run_command, found["orphans"])
        if removed:
            text = "Removed containers no Compose file defines any more (volumes kept): " + ", ".join(removed)
            print(f"   {text}", flush=True)
            self.append_console(text)
        if failed:
            text = "Could not remove containers no Compose file defines any more: " + "; ".join(failed)
            print(f"⚠ {text}", flush=True)
            self.append_console(text)
        return removed

    def run(self):
        self._run()
        if self.post_check_due:
            code = post_check.run(self.post_check_mode, self.compose_file, self.dev_mode)
            if code:
                sys.exit(code)

    def resolve_post_check(self) -> None:
        """Settle the post-deploy check before the deploy starts; an unknown value exits 2."""
        deploying = not (
            self.down_mode or self.restart_mode or self.pull_only_mode or self.pin_resident is not None
        )
        if not deploying:
            return
        try:
            self.post_check_mode = post_check.resolve(self.post_check_flag, os.environ)
        except post_check.PostCheckError as exc:
            print(f"✖ {exc}", file=sys.stderr)
            sys.exit(2)

    def _run(self):
        try:
            argv = _normalize_leading_global_options(sys.argv[1:])
            pipeline_configured = False
            if not argv or argv[0] not in TERMINAL_BOUND_COMMANDS:
                install_hangup_guard()
            if any(
                token == "-uo" or token.startswith("--update-only")
                for token in argv
            ):
                print(
                    "✖ -uo/--update-only has been replaced by 'composer pull'.",
                    file=sys.stderr,
                )
                sys.exit(2)
            if argv and argv[0] in REMOVED_COMMANDS:
                print(
                    f"✖ '{argv[0]}' was removed. Use 'composer {REMOVED_COMMANDS[argv[0]]}'.",
                    file=sys.stderr,
                )
                sys.exit(2)
            if argv and argv[0] == "self":
                if len(argv) == 1 or argv[1] in {"-h", "--help"}:
                    print(_group_usage("self", ["update"]))
                    return
                if argv[1] != "update":
                    print(_group_usage("self", ["update"]), file=sys.stderr)
                    sys.exit(2)
                print("Note: 'self update' is deprecated; use 'composer update self'.", file=sys.stderr)
                self.handle_update_self(argv[2:])
                return
            # Wrapper 7 resolves the pin with `update self --pin` from the
            # deployer it runs; an older wrapper passes a bare `update self`
            # and still gets the pull for its next run.
            if argv and argv[0] == "update" and "self" in argv[1:]:
                self_args = _update_self_args(argv[1:])
                if self_args is None:
                    print(
                        "Usage: composer update self [--pin] [--allow-downgrade] "
                        "[--allow-unverified-composer]  (updates only the deployer; "
                        "takes no services or update options)",
                        file=sys.stderr,
                    )
                    sys.exit(2)
                self.handle_update_self(self_args)
                return
            if argv and argv[0] == "run":
                self.handle_run(argv[1:])
                return
            if argv and argv[0] == "migrate":
                self.handle_migrate(argv[1:])
                return
            if argv and argv[0] == "dlux":
                from ..app_permissions import SHARED_UMASK
                from ..dlux_package_cli import parse_dlux_update_args, run_dlux_update

                commands = ["check", "update", "rollback", "channel"]
                if len(argv) == 1 or argv[1] in {"-h", "--help"}:
                    print(_group_usage("dlux", commands))
                    return
                if argv[1] not in commands:
                    print(_group_usage("dlux", commands), file=sys.stderr)
                    sys.exit(2)
                # These write the runtime volume (here, or in the sibling they re-run
                # in): group-writable like every other Composer writer there.
                os.umask(SHARED_UMASK)
                if argv[1] == "channel":
                    from ..dlux_package_cli import parse_dlux_channel_args, run_dlux_channel

                    channel_args = parse_dlux_channel_args(argv[2:])
                    sys.exit(run_dlux_channel(channel_args, argv[2:]))
                args = parse_dlux_update_args(argv[2:], action=argv[1])
                sys.exit(run_dlux_update(args, argv[2:]))
            if argv and argv[0] == "maintenance":
                from ..maintenance_cli import COMMANDS as maintenance_commands, run_maintenance

                if len(argv) == 1 or argv[1] in {"-h", "--help"}:
                    print(_group_usage("maintenance", maintenance_commands))
                    return
                if argv[1] not in maintenance_commands:
                    print(_group_usage("maintenance", maintenance_commands), file=sys.stderr)
                    sys.exit(2)
                sys.exit(run_maintenance(argv[1], argv[2:]))
            if argv and argv[0] == "relay":
                from ..relay_cli import COMMANDS as relay_commands, run_relay

                if len(argv) == 1 or argv[1] in {"-h", "--help"}:
                    print(_group_usage("relay", relay_commands))
                    return
                if argv[1] not in relay_commands:
                    print(_group_usage("relay", relay_commands), file=sys.stderr)
                    sys.exit(2)
                sys.exit(run_relay(argv[1], argv[2:]))
            if argv and argv[0] == "app-permissions":
                from ..app_permissions import run_cli

                sys.exit(run_cli(argv[1:]))
            if argv and argv[0] == "agent":
                commands = ["check", "update", "restart", "off", "watch", "run", "enable"]
                if len(argv) == 1 or argv[1] in {"-h", "--help"}:
                    print(_group_usage("agent", commands))
                    return
                action = argv[1]
                if action == "check":
                    from ..watcher import run_agent_check

                    sys.exit(run_agent_check(parse_agent_check_args(argv[2:])))
                if action == "update":
                    self.configure_agent_update(argv[2:])
                    pipeline_configured = True
                elif action == "restart":
                    self.configure_agent_restart(argv[2:])
                    pipeline_configured = True
                elif action == "off":
                    self.configure_agent_off(argv[2:])
                    pipeline_configured = True
                elif action == "watch":
                    from ..watcher import run_watch

                    sys.exit(run_watch(parse_watch_args(argv[2:])))
                elif action == "run":
                    from ..agent import run_agent

                    stopping = stop_on_sigterm()
                    code = run_agent(parse_agent_args(argv[2:]))
                    sys.exit(0 if stopping["signalled"] else code)
                elif action == "enable":
                    from ..agent_installer import run_enable_agent

                    sys.exit(run_enable_agent(parse_enable_agent_args(argv[2:])))
                else:
                    print(_group_usage("agent", commands), file=sys.stderr)
                    sys.exit(2)
            if argv and argv[0] == "executor":
                commands = ["run", "enable"]
                if len(argv) == 1 or argv[1] in {"-h", "--help"}:
                    print(_group_usage("executor", commands))
                    return
                if argv[1] == "run":
                    from ..executor import run_executor

                    stopping = stop_on_sigterm()
                    code = run_executor(parse_executor_args(argv[2:]))
                    sys.exit(0 if stopping["signalled"] else code)
                if argv[1] == "enable":
                    from ..agent_installer import run_enable_executor

                    sys.exit(run_enable_executor(parse_enable_executor_args(argv[2:])))
                print(_group_usage("executor", commands), file=sys.stderr)
                sys.exit(2)
            if not pipeline_configured:
                if argv and argv[0] in {"log", "logs"}:
                    self.handle_log(argv[1:])
                    return
                if argv and argv[0] == "check":
                    sys.exit(self.run_checkup(parse_check_args(argv[1:])))
                if argv and argv[0] == "pre-check":
                    sys.exit(self.handle_pre_check(argv[1:]))
                if argv and argv[0] in {"restart", "-r", "--restart"}:
                    self.configure_restart(argv[1:])
                    pipeline_configured = True
                elif argv and argv[0] in {"stop", "down"}:
                    self.configure_stop(argv[1:], command=argv[0])
                    pipeline_configured = True
                elif argv and argv[0] == "update":
                    self.configure_update(argv[1:])
                    pipeline_configured = True
                elif argv and argv[0] == "pull":
                    self.configure_pull(argv[1:])
                    pipeline_configured = True
                else:
                    args = parse_args()

                    if args.version:
                        print(f"composer {self.composer_version}")
                        return
                    self.no_migrate = args.no_migrate
                    self.skip_config = args.skip_config
                    self.force_makemigrations = args.make_migrations
                    self.dev_mode = args.dev
                    self.compose_file = args.file
                    self.resolve_active_compose_files()

                    self.target_app = args.app
                    self.build_images = args.build
                    if args.update:
                        # -u: pull then recreate. A service name scopes both the pull
                        # and the recreate so only that service is updated and restarted
                        # (Compose still starts its dependencies; dependents are left
                        # untouched unless their own image changed).
                        self.update_images = True
                        if isinstance(args.update, str):
                            self.pull_service = args.update
                            self.up_service = args.update
                    self.down_mode = args.down
                    self.stop_command = "--down"
                    self.down_volumes = args.volumes
                    self.purge = args.purge
                    self.assume_yes = args.yes
                    self.post_check_flag = args.post_check
                    self.skip_pre_check = args.no_pre_check

                    # Status reporting + version gate config (env, overridable by flags).
                    self.status_file = args.status_file or os.environ.get("COMPOSER_STATUS_FILE") or None
                    self.log_file = os.environ.get("COMPOSER_LOG_FILE") or None
                    self.force = args.force
                    self.version_label = os.environ.get("COMPOSER_VERSION_LABEL") or None
                    self.active_version_file = os.environ.get("COMPOSER_ACTIVE_VERSION_FILE") or None
                    self.active_version_key = os.environ.get("COMPOSER_ACTIVE_VERSION_KEY") or None
                    self.exclude_services = parse_service_list(os.environ.get("COMPOSER_EXCLUDE_SERVICES"))

            conflict = project_name_conflict(self.active_compose_files)
            if conflict:
                print(f"✖ {conflict}", file=sys.stderr)
                sys.exit(2)
            self.resolve_post_check()
            self.resolve_pre_check()
            self.take_project_lock()
            self.extract_config()
            if self.dev_mode:
                # Dev mode always runs with debug on, regardless of the
                # compose's DEBUG/DEBUG_STATUS value or its absence.
                self.debug_mode = True

            self.discover_services(silent=True)

            if self.down_mode:
                if not self.confirm_stop():
                    sys.exit(1)
                scope = ", ".join(self.down_services) if self.down_services else "all services"
                action = (
                    "Stopping containers"
                    if self.down_services
                    else "Stopping and removing containers"
                )
                print(f"🛑 {action} ({scope})...")
                if self.down_volumes or self.purge:
                    print("   (Volumes will be removed)")
                if self.purge:
                    print("   (Purging built images, networks, orphans, and build cache)")
                ok, err = self.down_containers()
                if not ok:
                    print(f"✖ Failed to stop containers:\n  {err.strip()}")
                    sys.exit(1)
                if not self.down_services:
                    self.remove_orphan_containers_on_down()
                if self.purge:
                    cache_ok, cache_err = self.prune_build_cache()
                    if not cache_ok:
                        print(f"⚠ Failed to prune build cache:\n  {cache_err.strip()}")
                print("✅ Containers stopped")
                return

            if self.restart_mode:
                self.write_status("restarting")
                if self.services:
                    self.update_service_states()
                self.render()

                self.sections["secrets"] = RUNNING
                self.render()
                ok, err = self.resolve_secrets()
                if not ok:
                    self.sections["secrets"] = ERROR
                    self.write_status("failed", error=err)
                    self.render(err)
                    sys.exit(1)
                self.sections["secrets"] = OK

                self.sections["compose"] = RUNNING
                self.mark_services_updating(
                    self.restart_service or self.restart_services or None
                )
                self.render()
                ok, out, err = self.restart_containers()
                if not ok:
                    self.sections["compose"] = ERROR
                    diagnostics = self.collect_service_diagnostics(culprits=hook_failures(f"{out}\n{err}"))
                    detail = clarify_hook_lines(self.build_failure_detail(out, err, diagnostics))
                    self.write_status("failed", error=detail)
                    self.render(f"Failed to restart containers\n\n{detail}")
                    sys.exit(1)
                self.sections["compose"] = OK

                self.sections["health"] = RUNNING
                self.render()
                health_ok, health_detail = self.monitor_health()
                if not health_ok:
                    self.sections["health"] = ERROR
                    health_detail = self.keep_site_reachable(health_detail)
                    self.write_status("failed", error=health_detail)
                    self.render(health_detail)
                    sys.exit(1)
                self.sections["health"] = OK
                self.render()

                self.write_status("ready")
                print("\n🎉 Services restarted")
                return

            self.write_status("starting")
            if self.services:
                self.update_service_states()
            self.render()

            self.sections["secrets"] = RUNNING
            self.render()

            ok, err = self.resolve_secrets()
            if not ok:
                self.sections["secrets"] = ERROR
                self.write_status("failed", error=err)
                self.render(err)
                sys.exit(1)
            self.sections["secrets"] = OK

            if self.pin_resident is None:
                self.restore_resident_pin()

            if self.update_images:
                self.sections["pull"] = RUNNING
                self.mark_services_updating(self.pull_service)
                self.write_status("pulling")
                self.render()
                if self.pin_resident is not None:
                    ok, moved, detail = self.pin_resident_pair()
                    if not ok:
                        self.sections["pull"] = ERROR
                        self.write_status("failed", error=detail)
                        self.render(detail)
                        sys.exit(1)
                    if not moved:
                        self.sections["pull"] = OK
                        self.write_status("ready")
                        self.render()
                        print(f"\n✅ {detail}")
                        return
                elif self.hold_unpinned_resident_pair() is None:
                    detail = (
                        "The resident pair runs a moving Composer tag and moves only through "
                        "'./start.sh agent update', which pins the channel's signed release. "
                        "Nothing was pulled or recreated."
                    )
                    self.sections["pull"] = ERROR
                    self.write_status("failed", error=detail)
                    self.render(detail)
                    sys.exit(2)
                ok, out, err = (True, "", "") if self.resident_image_ready else self.pull_images()
                if not ok:
                    self.sections["pull"] = ERROR
                    detail = self.build_failure_detail(out, err) + registry_hint(f"{out}\n{err}")
                    self.write_status("failed", error=detail)
                    self.render(f"Failed to pull images\n\n{detail}")
                    sys.exit(1)
                self.sections["pull"] = OK

                if self.pull_only_mode:
                    self.write_status("pulled")
                    self.render()
                    print("\n✅ Images pulled")
                    return

                # Preflight version gate: refuse to recreate onto an older image
                # version than the deployment's active one (opt-in; see
                # VersionGateMixin). Runs after pull so the target label is local.
                gate_ok, gate_msg = self.preflight_version_gate()
                if not gate_ok:
                    self.sections["compose"] = ERROR
                    self.write_status("failed", error=gate_msg)
                    self.render(gate_msg)
                    sys.exit(1)

            self.sections["compose"] = RUNNING
            self.mark_services_updating(self.up_service)
            self.write_status("recreating")
            self.render()
            if not self.discover_services():
                self.sections["compose"] = ERROR
                detail = self.last_runtime_diagnostic or "Check the compose file and environment values."
                self.write_status("failed", error=detail)
                self.render("Failed to read compose services\n\n" + detail)
                sys.exit(1)
            if self.pin_resident is None:
                self.hold_older_resident_tag()

            # An app image older than the release that migrated the database
            # is refused before anything is recreated (finding #11).
            guard_ok, guard_msg = self.downgrade_guard()
            if not guard_ok:
                self.sections["compose"] = ERROR
                self.write_status("failed", error=guard_msg)
                self.render(guard_msg)
                sys.exit(1)
            if guard_msg:
                print(f"⚠ {guard_msg}")
            # `update` ran the stack gate after its pull.
            if not self.update_images:
                self.warn_stack_gate()

            # Repairs what is safe, and stops on what is certain to fail, while the
            # running stack is still untouched.
            go_on, why = self.run_pre_check()
            if not go_on:
                self.sections["compose"] = ERROR
                self.write_status("failed", error=why)
                self.render(why)
                sys.exit(EXIT_REFUSED)

            # A stack's first start creates the admin account only with ADMIN_PASS.
            self.ask_first_admin()

            # A DjangoLux image that runs as a non-root uid needs group access to
            # data a root image wrote. Granted here, before anything is recreated;
            # if it cannot be granted the running stack is left as it is.
            ready, note = self.prepare_app_data()
            if not ready:
                self.sections["compose"] = ERROR
                self.write_status("failed", error=note)
                self.render(note)
                sys.exit(1)
            if note:
                print(f"🔐 {note}")

            self.clear_interrupted_recreates()
            self.leave_out_ocr_without_engine()
            self.warn_orphan_containers()

            ok, out, err = self.launch_containers()
            # `up` ran the migrator whether or not it then succeeded.
            self.record_deployed_release()
            if not ok:
                self.sections["compose"] = ERROR
                diagnostics = self.collect_service_diagnostics(culprits=hook_failures(f"{out}\n{err}"))
                detail = clarify_hook_lines(self.build_failure_detail(out, err, diagnostics))
                detail = self.keep_site_reachable(detail)
                self.write_status("failed", error=detail)
                self.render(f"Failed to start containers\n\n{detail}")
                sys.exit(1)
            self.sections["compose"] = OK
            started, _ = self.ensure_edge_proxy()
            if started:
                self.emit_status("Compose", f"Started {', '.join(started)}, which Compose left stopped")

            self.sections["health"] = RUNNING
            self.render()

            health_ok, health_detail = self.monitor_health()
            if not health_ok:
                self.sections["health"] = ERROR
                health_detail = self.keep_site_reachable(health_detail)
                self.write_status("failed", error=health_detail)
                self.render(health_detail)
                sys.exit(1)
            self.sections["health"] = OK

            self.sections["post_start"] = RUNNING
            self.write_status("migrating")
            self.render()
            hooks_ok, hooks_detail = self.run_post_start_hooks()
            if not hooks_ok:
                self.sections["post_start"] = ERROR
                self.write_status("failed", error=hooks_detail)
                self.render(f"Failed to execute post_start commands\n\n{hooks_detail}")
                sys.exit(1)
            self.sections["post_start"] = OK
            # A crash loop slower than the settle window shows only now (R2-031).
            stable_ok, stable_detail = self.confirm_stable()
            if not stable_ok:
                self.sections["health"] = ERROR
                stable_detail = self.keep_site_reachable(stable_detail)
                self.write_status("failed", error=stable_detail)
                self.render(stable_detail)
                sys.exit(1)
            self.write_status("ready")
            self.render()

            print("\n🎉 Environment ready")
            self.deploy_warnings = [*(getattr(self, "deploy_warnings", None) or []), *self.no_admin_notice()]
            for warning in getattr(self, "deploy_warnings", None) or []:
                print(f"⚠ {warning}")
            # Run by ``run`` once the project lock is released: ``check --fix``
            # takes the same lock.
            self.post_check_due = self.post_check_mode != post_check.OFF

        except KeyboardInterrupt:
            self.handle_interrupt()
            raise SystemExit(130)
        finally:
            try:
                self.cleanup()
            finally:
                self.release_project_lock()
