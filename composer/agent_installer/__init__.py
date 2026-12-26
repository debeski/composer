"""Moves a project's Compose file to the resident pair (composer-executor and composer-agent) and to the DjangoLux runtime it needs. Every change is a dry run first, is validated with docker compose config, and archives the original."""

from .agent_secrets import (
    _hide_agent_secrets, _maskable, AGENT_MASKS, AGENT_SECRETS_MASK, drop_stale_masks, readable_secrets,
)
from .compose_blocks import (
    _block_bodies, _environment_value, _service_block_span, _service_names, AgentInstallError, COMPOSER_AGENT_END,
    COMPOSER_AGENT_START,
)
from .composer_image import composer_images_in_block, pin_composer_image, retag_composer_image, switch_composer_channel
from .dev_override import _transform_dev_init_override, migrate_dlux_dev_override
from .dlux_version import parse_dlux_version, version_text
from .guarded_apply import _apply_stack_migration, _write_compose
from .init_containers import _transform_to_init_containers, init_container_host
from .migrations import (
    dlux_runtime_migration_floor, enable_agent, enable_executor, enable_post_start_label, install_composer_stack,
    migrate_dlux_init_containers, migrate_dlux_updater, normalize_restart_labels, run_enable_agent, run_enable_executor,
)
from .packaged_runtime import (
    _migrate_dlux_updater_command, _runtime_migration_floor, DLUX_PACKAGED_RUNTIME_MIN, DLUX_SMTP_RELAY_MIN,
)
from .resident_block import _hardened_stack, COMPOSER_EXEC_SOCKET_PATH, SAFE_RESTART_CANDIDATES
from .resident_repairs import _drop_docker_proxy, _ensure_deployer_read_cap, _ensure_registry_login
from .service_labels import _ensure_restart_labels, _transform_post_start_to_label, RESTART_LABELS
from .topology_transforms import _transform_compose, _transform_to_hardened, _transform_to_installed

__all__ = [
    "_apply_stack_migration", "_block_bodies", "_drop_docker_proxy", "_ensure_deployer_read_cap",
    "_ensure_registry_login", "_ensure_restart_labels", "_environment_value", "_hardened_stack", "_hide_agent_secrets",
    "_maskable", "_migrate_dlux_updater_command", "_runtime_migration_floor", "_service_block_span", "_service_names",
    "_transform_compose", "_transform_dev_init_override", "_transform_post_start_to_label", "_transform_to_hardened",
    "_transform_to_init_containers", "_transform_to_installed", "_write_compose", "AGENT_MASKS", "AGENT_SECRETS_MASK",
    "AgentInstallError", "COMPOSER_AGENT_END", "COMPOSER_AGENT_START", "COMPOSER_EXEC_SOCKET_PATH",
    "composer_images_in_block", "DLUX_PACKAGED_RUNTIME_MIN", "dlux_runtime_migration_floor", "DLUX_SMTP_RELAY_MIN",
    "drop_stale_masks", "enable_agent", "enable_executor", "enable_post_start_label", "init_container_host",
    "install_composer_stack", "migrate_dlux_dev_override", "migrate_dlux_init_containers", "migrate_dlux_updater",
    "normalize_restart_labels", "parse_dlux_version", "pin_composer_image", "readable_secrets", "RESTART_LABELS",
    "retag_composer_image", "run_enable_agent", "run_enable_executor", "SAFE_RESTART_CANDIDATES",
    "switch_composer_channel", "version_text",
]
