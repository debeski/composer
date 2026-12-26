"""Runs a command from start to end: routes it, then stops, restarts or deploys the stack, with its exit codes and the check after a healthy deploy."""

import os
import sys
from typing import List, NoReturn

from .. import orphan_containers, post_check
from ..constants import ERROR, OK, RUNNING
from ..pre_check import EXIT_REFUSED
from .command_line import _normalize_leading_global_options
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
    def remove_orphan_containers_on_down(self) -> List[str]:
        """Remove the project's containers no Compose file defines, before an unscoped down (E28):
        one that runs keeps the project's network, and with ``-v`` its volumes, in use.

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
            if not self._route(_normalize_leading_global_options(sys.argv[1:])):
                return
            self._settle_run()
            if self.down_mode:
                self._stop()
                return
            try:
                self._restart() if self.restart_mode else self._deploy()
            finally:
                self._show_warnings()
        except KeyboardInterrupt:
            self.handle_interrupt()
            raise SystemExit(130)
        finally:
            try:
                self.cleanup()
            finally:
                self.release_project_lock()

    def _settle_run(self) -> None:
        """What every pipeline needs first. Refusals come before the lock, the lock before the first Compose call."""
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
        # The secrets are not loaded yet, so a failure here means nothing.
        self.discover_services(silent=True)

    def _fail(self, section: str, detail: str, *, title: str = "", code: int = 1) -> NoReturn:
        """End the run: ``section`` is red, the status file and the screen say why."""
        self.sections[section] = ERROR
        self.write_status("failed", error=detail)
        self.render(f"{title}\n\n{detail}" if title else detail)
        sys.exit(code)

    def _stop(self) -> None:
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
        if not self.down_services:
            self.remove_orphan_containers_on_down()
        ok, err = self.down_containers()
        if not ok:
            print(f"✖ Failed to stop containers:\n  {err.strip()}")
            sys.exit(1)
        if self.purge:
            cache_ok, cache_err = self.prune_build_cache()
            if not cache_ok:
                print(f"⚠ Failed to prune build cache:\n  {cache_err.strip()}")
        print("✅ Containers stopped")

    def _restart(self) -> None:
        self.write_status("restarting")
        self._show_start()
        self._load_secrets()
        self.sections["compose"] = RUNNING
        named = self.restart_service or self.restart_services or None
        if not self.services and not (named and self.all_excluded):
            self._read_services()
        self.mark_services_updating(named)
        self.render()
        ok, out, err = self.restart_containers()
        if not ok:
            self.sections["compose"] = ERROR
            detail = self.start_failure(out, err)
            self._fail("compose", detail, title="Failed to restart containers")
        self.sections["compose"] = OK
        self._watch_health()
        self.render()
        self.write_status("ready")
        print("\n🎉 Services restarted")

    def _deploy(self) -> None:
        """The start and the update, phase by phase. Up to ``_bring_up`` the running stack is untouched."""
        self.write_status("starting")
        self._show_start()
        self._load_secrets()
        if self.pin_resident is None:
            self.restore_resident_pin()
        if self.update_images and not self._pull():
            return
        self._prepare()
        self._bring_up()
        self._watch_health()
        self._run_hooks()
        self._announce_ready()

    def _show_warnings(self) -> None:
        """The run's warnings once more, below its last screen, however it ended."""
        for warning in getattr(self, "deploy_warnings", None) or []:
            print(f"⚠ {warning}", flush=True)

    def _show_start(self) -> None:
        if self.services:
            self.update_service_states()
        self.render()

    def _load_secrets(self) -> None:
        self.sections["secrets"] = RUNNING
        self.render()
        ok, err = self.resolve_secrets()
        if not ok:
            self._fail("secrets", err)
        self.sections["secrets"] = OK

    def _read_services(self) -> None:
        """Find the services again: a value only the secrets hold can keep Compose from reading the files before."""
        if not self.discover_services():
            detail = self.last_runtime_diagnostic or "Check the compose file and environment values."
            self._fail("compose", detail, title="Failed to read compose services")

    def _pull(self) -> bool:
        """Fetch the images. False when the run ends here: a ``pull``, or a resident pair with nothing to update."""
        self.sections["pull"] = RUNNING
        self.mark_services_updating(self.pull_service)
        self.write_status("pulling")
        self.render()
        if self.pin_resident is not None:
            ok, moved, detail = self.pin_resident_pair()
            if not ok:
                self._fail("pull", detail)
            if not moved:
                self.sections["pull"] = OK
                self.write_status("ready")
                self.render()
                print(f"\n✅ {detail}")
                return False
        elif self.hold_unpinned_resident_pair() is None:
            self._fail(
                "pull",
                "The resident pair runs a moving Composer tag and moves only through "
                "'./start.sh agent update', which pins the channel's signed release. "
                "Nothing was pulled or recreated.",
                code=2,
            )
        ok, out, err = (True, "", "") if self.resident_image_ready else self.pull_images()
        if not ok:
            self.sections["pull"] = ERROR
            detail = self.build_failure_detail(out, err) + registry_hint(f"{out}\n{err}")
            self._fail("pull", detail, title="Failed to pull images")
        self.sections["pull"] = OK

        if self.pull_only_mode:
            self.write_status("pulled")
            self.render()
            print("\n✅ Images pulled")
            return False

        # Preflight version gate: refuse to recreate onto an older image
        # version than the deployment's active one (opt-in; see
        # VersionGateMixin). Runs after pull so the target label is local.
        gate_ok, gate_msg = self.preflight_version_gate()
        if not gate_ok:
            self._fail("compose", gate_msg)
        return True

    def _prepare(self) -> None:
        """Everything that can still refuse or repair before a container changes, in the order it needs.

        The services are read again, now with the secrets. The downgrade guard may fetch a missing app image, which
        the stack gate then reads; the data access comes last of the refusals, because it changes real data.
        """
        self.sections["compose"] = RUNNING
        self.mark_services_updating(self.up_service)
        self.write_status("recreating")
        self.render()
        self._read_services()
        if self.pin_resident is None:
            self.hold_older_resident_tag()

        # An app image older than the release that migrated the database
        # is refused before anything is recreated (finding #11).
        guard_ok, guard_msg = self.downgrade_guard()
        if not guard_ok:
            self._fail("compose", guard_msg)
        if guard_msg:
            print(f"⚠ {guard_msg}")
        # `update` ran the stack gate after its pull.
        if not self.update_images:
            self.warn_stack_gate()

        # Repairs what is safe, and stops on what is certain to fail, while the
        # running stack is still untouched.
        go_on, why = self.run_pre_check()
        if not go_on:
            self.stop_started_database()
            self._fail("compose", why, code=EXIT_REFUSED)

        # A stack's first start creates the admin account only with ADMIN_PASS.
        self.ask_first_admin()

        # A DjangoLux image that runs as a non-root uid needs group access to
        # data a root image wrote. Granted here, before anything is recreated;
        # if it cannot be granted the running stack is left as it is.
        ready, note = self.prepare_app_data(self.services_up_reaches())
        if not ready:
            self.stop_started_database()
            self._fail("compose", note)
        if note:
            print(f"🔐 {note}")

        self.clear_interrupted_recreates()
        self.leave_out_ocr_without_engine()
        self.leave_out_celery_without_celery()
        self.warn_orphan_containers()
        self.warn_old_dlux()

    def _bring_up(self) -> None:
        ok, out, err = self.launch_containers()
        # `up` ran the migrator whether or not it then succeeded.
        self.record_deployed_release()
        if not ok:
            self.sections["compose"] = ERROR
            detail = self.start_failure(out, err)
            self._fail("compose", self.keep_site_reachable(detail), title="Failed to start containers")
        self.sections["compose"] = OK
        started, _ = self.ensure_edge_proxy()
        if started:
            self.emit_status("Compose", f"Started {', '.join(started)}, which Compose left stopped")

    def _watch_health(self) -> None:
        self.sections["health"] = RUNNING
        self.render()
        health_ok, health_detail = self.monitor_health()
        if not health_ok:
            self.sections["health"] = ERROR
            self._fail("health", self.keep_site_reachable(health_detail))
        self.sections["health"] = OK

    def _run_hooks(self) -> None:
        """The post-start commands, then a second look at the containers."""
        self.sections["post_start"] = RUNNING
        self.write_status("migrating")
        self.render()
        hooks_ok, hooks_detail = self.run_post_start_hooks()
        if not hooks_ok:
            self._fail("post_start", hooks_detail, title="Failed to execute post_start commands")
        self.sections["post_start"] = OK
        # A crash loop slower than the settle window shows only now (R2-031).
        stable_ok, stable_detail = self.confirm_stable()
        if not stable_ok:
            self.sections["health"] = ERROR
            self._fail("health", self.keep_site_reachable(stable_detail))

    def _announce_ready(self) -> None:
        self.write_status("ready")
        self.render()

        print("\n🎉 Environment ready")
        self.deploy_warnings = [*(getattr(self, "deploy_warnings", None) or []), *self.no_admin_notice()]
        # Run by ``run`` once the project lock is released: ``check --fix``
        # takes the same lock.
        self.post_check_due = self.post_check_mode != post_check.OFF
