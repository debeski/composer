"""The composer command: reads the command line, routes it, and runs the deploy, update, restart and stop pipelines. DockerComposeLauncher is the one object the rest of Composer drives a stack with."""

from ..post_start_hooks import PostStartHooksMixin
from ..health_monitor import HealthMonitorMixin
from ..checkup import CheckupMixin
from ..config import ConfigMixin
from ..secrets_manager import SecretsMixin
from ..version_gate import VersionGateMixin
from ..pre_check import PreCheckMixin
from ..downgrade_guard import DowngradeGuardMixin
from ..status_writer import StatusWriterMixin
from ..docker_compose_manager import DockerComposeMixin
from ..rendering import RenderingMixin
from .before_up import BeforeUpMixin, OCR_PROBE
from .command_line import stop_on_sigterm, TERMINAL_BOUND_COMMANDS
from .composer_pin import ComposerPinMixin, DEFAULT_SELF_IMAGE
from .pipeline import PipelineMixin, registry_hint
from .pipeline_settings import PipelineSettingsMixin
from .project_name import default_project_name, project_name_conflict
from .routing import RoutingMixin
from .resident_hold import ResidentHoldMixin
from .run_state import RunStateMixin
from .terminal_commands import TerminalCommandsMixin


class DockerComposeLauncher(
    RunStateMixin,
    TerminalCommandsMixin,
    PipelineSettingsMixin,
    ResidentHoldMixin,
    ComposerPinMixin,
    BeforeUpMixin,
    RoutingMixin,
    PipelineMixin,
    PostStartHooksMixin,
    HealthMonitorMixin,
    CheckupMixin,
    ConfigMixin,
    SecretsMixin,
    VersionGateMixin,
    PreCheckMixin,
    DowngradeGuardMixin,
    StatusWriterMixin,
    DockerComposeMixin,
    RenderingMixin,
):
    """One Composer run: reads the command line, then checks, deploys, updates, restarts or stops the stack."""


__all__ = [
    "default_project_name", "DEFAULT_SELF_IMAGE", "DockerComposeLauncher", "OCR_PROBE", "project_name_conflict",
    "registry_hint", "stop_on_sigterm", "TERMINAL_BOUND_COMMANDS",
]
