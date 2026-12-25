"""Turns the arguments of update, pull, restart, stop and the agent commands into the settings the pipelines read, and asks before a stop destroys data."""

import os
import sys

from .. import confirmation
from ..cli import (
    parse_agent_off_args, parse_agent_restart_args, parse_agent_update_args, parse_args, parse_pull_args, parse_restart_args,
    parse_stop_args, parse_update_args,
)
from ..constants import EXECUTOR_SERVICE
from ..service_selection import parse_service_list

AGENT_SERVICE = "composer-agent"


class PipelineSettingsMixin:
    """Configures the update, pull, restart and stop pipelines from their arguments."""

    def configure_start(self) -> bool:
        """The plain start: only flags, which ``parse_args`` reads from the process itself. False when it was ``--version``."""
        args = parse_args()

        if args.version:
            print(f"composer {self.composer_version}")
            return False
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
        self.runtime_gate_service = os.environ.get("COMPOSER_RUNTIME_GATE_SERVICE") or None
        self.exclude_services = parse_service_list(os.environ.get("COMPOSER_EXCLUDE_SERVICES"))
        return True

    def configure_update(self, argv):
        """Configure `composer update [opts] [service...]` for the update pipeline."""
        update_args = parse_update_args(argv)
        self.update_images = True
        self.pull_only_mode = False
        if update_args.service:
            self.pull_service = list(update_args.service)
            self.up_service = list(update_args.service)
        self.compose_file = update_args.file
        self.dev_mode = update_args.dev
        self.build_images = update_args.build
        self.force = update_args.force
        self.no_migrate = update_args.no_migrate
        self.skip_config = update_args.skip_config
        self.force_makemigrations = update_args.make_migrations
        self.target_app = update_args.app
        self.post_check_flag = update_args.post_check
        self.skip_pre_check = update_args.no_pre_check
        self.resolve_active_compose_files()
        self.status_file = (
            update_args.status_file or os.environ.get("COMPOSER_STATUS_FILE") or None
        )
        self.log_file = os.environ.get("COMPOSER_LOG_FILE") or None
        self.version_label = os.environ.get("COMPOSER_VERSION_LABEL") or None
        self.active_version_file = os.environ.get("COMPOSER_ACTIVE_VERSION_FILE") or None
        self.active_version_key = os.environ.get("COMPOSER_ACTIVE_VERSION_KEY") or None
        self.runtime_gate_service = os.environ.get("COMPOSER_RUNTIME_GATE_SERVICE") or None
        self.exclude_services = parse_service_list(
            os.environ.get("COMPOSER_EXCLUDE_SERVICES")
        )

    def configure_pull(self, argv):
        pull_args = parse_pull_args(argv)
        self.update_images = True
        self.pull_only_mode = True
        if pull_args.service:
            self.pull_service = list(pull_args.service)
        self.compose_file = pull_args.file
        self.dev_mode = pull_args.dev
        self.resolve_active_compose_files()
        self.status_file = (
            pull_args.status_file or os.environ.get("COMPOSER_STATUS_FILE") or None
        )
        self.log_file = os.environ.get("COMPOSER_LOG_FILE") or None
        self.exclude_services = parse_service_list(
            os.environ.get("COMPOSER_EXCLUDE_SERVICES")
        )

    @staticmethod
    def _agent_target_argv(args, *, status_file=False):
        argv = []
        if args.dev:
            argv.append("-d")
        if args.file:
            argv.extend(["-f", args.file])
        if status_file and args.status_file:
            argv.extend(["--status-file", args.status_file])
        argv.append(AGENT_SERVICE)
        return argv

    def _resident_pair_scope(self):
        """Resident services the agent-* commands act on: composer-agent, plus
        composer-executor when the hardened topology defines it.

        `agent update` in particular must recreate both from the one shared image
        so they can never drift to different versions (both are debeski/composer).
        Legacy stacks with no executor resolve to just composer-agent.
        """
        pair = [AGENT_SERVICE]
        try:
            if not getattr(self, "active_compose_files", None):
                self.resolve_active_compose_files()
            ok, out, _ = self.run_docker_compose(["config", "--services"], timeout=10)
            if ok:
                defined = {s.strip() for s in out.splitlines() if s.strip()}
                if EXECUTOR_SERVICE in defined:
                    pair.append(EXECUTOR_SERVICE)
        except Exception:
            pass
        return pair

    def configure_agent_update(self, argv):
        args = parse_agent_update_args(argv)
        self.configure_update(self._agent_target_argv(args, status_file=True))
        self.pin_resident = {
            "allow_downgrade": args.allow_downgrade,
            "allow_unverified": args.allow_unverified_composer,
        }
        # This run replaces the resident pair, never the application service, so
        # there is nothing to migrate or collect — suppress the hook itself
        # rather than asking the migrator to skip part of its work.
        self.skip_post_start = True
        self.active_version_file = None
        self.active_version_key = None
        pair = self._resident_pair_scope()
        self.pull_service = list(pair)
        self.up_service = list(pair)
        self.monitored_services = list(pair)
        self.exclude_services = [
            service for service in self.exclude_services if service not in pair
        ]

    def configure_agent_restart(self, argv):
        args = parse_agent_restart_args(argv)
        self.configure_restart(self._agent_target_argv(args, status_file=True))
        pair = self._resident_pair_scope()
        # Use the multi-service list form (restart_service singular is bypassed).
        self.restart_service = None
        self.restart_services = list(pair)
        self.monitored_services = list(pair)
        self.exclude_services = [
            service for service in self.exclude_services if service not in pair
        ]

    def configure_agent_off(self, argv):
        args = parse_agent_off_args(argv)
        self.configure_stop(
            self._agent_target_argv(args),
            command="agent off",
        )
        self.down_services = self._resident_pair_scope()

    def configure_stop(self, argv, command="stop"):
        """Configure `composer stop [opts] [service...]` for the down pipeline."""
        stop_args = parse_stop_args(argv, prog=f"composer {command}")
        if stop_args.service and (stop_args.volumes or stop_args.purge):
            print(
                f"✖ {command}: -v/--volumes and -p/--purge act on the whole project "
                "and cannot be scoped to services.\n"
                f"  Drop the service names, or run 'composer {command}' with them and "
                "no destructive flag.",
                file=sys.stderr,
            )
            sys.exit(2)
        self.stop_command = command
        self.down_mode = True
        self.down_volumes = stop_args.volumes
        self.purge = stop_args.purge
        self.down_services = list(stop_args.service)
        self.assume_yes = stop_args.yes
        self.compose_file = stop_args.file
        self.dev_mode = stop_args.dev
        self.resolve_active_compose_files()

    def confirm_stop(self) -> bool:
        """Gate volume/image destruction behind an explicit y/yes."""
        if not (self.down_volumes or self.purge):
            return True
        flag = "--purge" if self.purge else "--volumes"
        action = f"composer {self.stop_command} {flag} permanently destroys project data"
        consequences = ["Named volumes are removed (databases, uploads, caches)."]
        if self.purge:
            consequences.append("Locally built untagged images and orphan containers are removed.")
            consequences.append("Dangling builder cache is pruned (host-wide, unreferenced only).")
        consequences.append(f"Compose files: {', '.join(self.active_compose_files)}")
        return confirmation.confirm(action, consequences, assume_yes=self.assume_yes)

    def configure_restart(self, argv):
        """Configure `composer restart [opts] [service...]` for the restart pipeline.

        One service keeps the single-service form; several go to Compose in one
        `restart`, in the order given, like `docker compose restart web worker`.
        """
        restart_args = parse_restart_args(argv)
        self.restart_mode = True
        named = list(dict.fromkeys(restart_args.service or []))
        self.restart_service = named[0] if len(named) == 1 else None
        self.restart_services = named if len(named) > 1 else []
        self.compose_file = restart_args.file
        self.dev_mode = restart_args.dev
        self.resolve_active_compose_files()
        self.status_file = (
            restart_args.status_file
            or os.environ.get("COMPOSER_STATUS_FILE")
            or None
        )
        self.log_file = os.environ.get("COMPOSER_LOG_FILE") or None
        self.exclude_services = parse_service_list(
            os.environ.get("COMPOSER_EXCLUDE_SERVICES")
        )
        if not self.restart_service and not self.restart_services:
            self.restart_services = parse_service_list(
                os.environ.get("COMPOSER_RESTART_SERVICES")
            )
            excluded = set(self.exclude_services)
            self.restart_services = [
                service for service in self.restart_services if service not in excluded
            ]
