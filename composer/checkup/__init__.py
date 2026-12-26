"""`composer check`: a doctor for the outside of a DjangoLux stack, and the repairs of `check --fix`."""

from ..config import ConfigMixin
from ..secrets_manager import SecretsMixin
from .allowed_updates import AllowedUpdatesMixin, policy_readers
from .app_data_access import AppDataAccessMixin
from .app_secrets import AppSecretsMixin
from .apply_fixes import ApplyFixesMixin
from .celery_service import CeleryServiceMixin
from .check_run import CheckRunMixin
from .compose_files import ComposeFilesMixin
from .composer_channel import ComposerChannelMixin
from .composer_switch import ComposerSwitchMixin
from .container_states import ContainerStatesMixin
from .deployment_environment import DeploymentEnvironmentMixin
from .diagnosis import DiagnosisMixin
from .dlux_release import DluxReleaseMixin
from .docker_authority import DockerAuthorityMixin
from .findings import FAIL, OK, repair_trouble, WARN
from .fix_plan import FixPlanMixin
from .launch_wrappers import LaunchWrappersMixin
from .layout_plan import LayoutPlanMixin
from .layout_repairs import LayoutRepairsMixin
from .leftover_services import LeftoverServicesMixin
from .lifecycle_forecast import LifecycleForecastMixin
from .mail_relay import MailRelayMixin
from .operator_answers import OperatorAnswersMixin
from .passwords import PasswordsMixin
from .proxy_files import _proxy_complaint, ProxyFilesMixin
from .proxy_plan import ProxyPlanMixin
from .proxy_repairs import ProxyRepairsMixin
from .published_page import PublishedPageMixin
from .proxy_reload import ProxyReloadMixin
from .recreation import RecreationMixin
from .redis_data import RedisDataMixin
from .registry_access import RegistryAccessMixin
from .resident_pair import ResidentPairMixin
from .running_services import RunningServicesMixin
from .scaffold_drift import ScaffoldDriftMixin
from .schema_repairs import SchemaRepairsMixin
from .secrets_access import SecretsAccessMixin
from .server_repairs import ServerRepairsMixin
from .setting_plan import SettingPlanMixin
from .setting_repairs import SettingRepairsMixin
from .shared_environment import SharedEnvironmentMixin
from .stack_file_state import StackFileStateMixin
from .stored_files import StoredFilesMixin
from .task_worker import TaskWorkerMixin
from .visitor_entry import VisitorEntryMixin
from .unfinished_work import UnfinishedWorkMixin
from .update_leftovers import UpdateLeftoversMixin


class CheckupMixin(
    ComposeFilesMixin,
    DluxReleaseMixin,
    StackFileStateMixin,
    DeploymentEnvironmentMixin,
    SecretsAccessMixin,
    PasswordsMixin,
    DockerAuthorityMixin,
    ResidentPairMixin,
    LeftoverServicesMixin,
    PublishedPageMixin,
    ProxyFilesMixin,
    StoredFilesMixin,
    VisitorEntryMixin,
    ScaffoldDriftMixin,
    LaunchWrappersMixin,
    AppDataAccessMixin,
    AllowedUpdatesMixin,
    AppSecretsMixin,
    MailRelayMixin,
    RegistryAccessMixin,
    ComposerChannelMixin,
    ComposerSwitchMixin,
    ContainerStatesMixin,
    RunningServicesMixin,
    SharedEnvironmentMixin,
    TaskWorkerMixin,
    CeleryServiceMixin,
    RedisDataMixin,
    ProxyReloadMixin,
    RecreationMixin,
    UnfinishedWorkMixin,
    UpdateLeftoversMixin,
    LifecycleForecastMixin,
    LayoutPlanMixin,
    ProxyPlanMixin,
    SettingPlanMixin,
    FixPlanMixin,
    OperatorAnswersMixin,
    ServerRepairsMixin,
    ProxyRepairsMixin,
    SettingRepairsMixin,
    LayoutRepairsMixin,
    SchemaRepairsMixin,
    ApplyFixesMixin,
    DiagnosisMixin,
    CheckRunMixin,
    ConfigMixin,
    SecretsMixin,
):
    """`composer check` — a doctor for the *outside* of a DLUX stack.

    Composer owns host/compose/secrets/topology checks and relays the deep,
    app-level checks to the container (`--deep`). It replaces one-off migration
    commands: everything the operator must verify before/around a deploy lives
    here, and safe fixes route through the same guarded transforms.
    """


__all__ = [
    "_proxy_complaint", "CheckupMixin", "FAIL", "OK", "policy_readers", "repair_trouble", "WARN",
]
