"""Everything Composer asks of Docker Compose: running it, reading the project's services and their state, and starting, restarting, recreating, pulling and stopping them."""

from ..output_utils import OutputUtilsMixin
from ..subprocess_runner import SubprocessRunnerMixin
from .attached_commands import AttachedCommandsMixin
from .compose_command import ComposeCommandMixin
from .container_operations import ContainerOperationsMixin
from .edge_proxy import EdgeProxyMixin
from .project_services import ProjectServicesMixin
from .runtime_override import RuntimeOverrideMixin
from .service_state import ServiceStateMixin


class DockerComposeMixin(
    RuntimeOverrideMixin,
    ComposeCommandMixin,
    ProjectServicesMixin,
    ServiceStateMixin,
    EdgeProxyMixin,
    ContainerOperationsMixin,
    AttachedCommandsMixin,
    OutputUtilsMixin,
    SubprocessRunnerMixin,
):
    """Everything the launcher asks of Docker Compose for this project."""


__all__ = [
    "DockerComposeMixin",
]
