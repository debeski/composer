"""Words and patterns that several modules share."""

import re

IDLE = "idle"
RUNNING = "running"
OK = "ok"
ERROR = "error"

SERVICE_NOT_SEEN = "not_seen"
SERVICE_STARTING = "starting"
SERVICE_HEALTHY = "healthy"
SERVICE_FAILED = "failed"
# In flight: the container is being replaced, so the health it reported before
# the update says nothing about the deployment being applied.
SERVICE_UPDATING = "updating"

ANSI_ESCAPE_RE = re.compile(r"\x1B\[[0-?]*[ -/]*[@-~]")
ERROR_KEYWORDS = (
    "error",
    "failed",
    "denied",
    "exception",
    "traceback",
    "invalid",
    "not found",
    "exit code",
    "exited with code",
    "no such",
    "unhealthy",
    "permission",
)
PROGRESS_KEYWORDS = (
    "building",
    "pulling",
    "creating",
    "created",
    "starting",
    "started",
    "waiting",
    "healthy",
    "built",
    "loaded",
    "exporting",
    "extracting",
    "downloading",
    "transferring",
)

VERSION_FILE_NAME = "VERSION"
DEFAULT_COMPOSER_VERSION = "0.0.0"
DEFAULT_RESIDENT_SERVICE = "composer-updater"
# The services that read COMPOSER_VERSION: DjangoLux's web and worker (System
# info, the agent snapshot; celery is the worker before DjangoLux 1.16) and the
# resident agent (deployer_version; composer-updater before the pair). Given to
# any other service, every Composer upgrade would change its config hash and
# recreate db, redis and the proxy with it. The secrets go only to the service
# DEFAULT_RESIDENT_SERVICE names, never to composer-agent.
COMPOSER_VERSION_SERVICES = ("web", "worker", "celery", "composer-agent", "composer-updater")
# The privileged Docker-authority role; the network-facing agent holds none.
EXECUTOR_SERVICE = "composer-executor"
INHERITED_SECRET_KEYS_ENV = "COMPOSER_INHERITED_SECRET_KEYS"
# Service label naming a command composer runs once the stack is healthy. Compose
# ignores it, unlike a native post_start hook, so there is exactly one runner.
POST_START_LABEL = "org.dlux.post-start"
# Compose interpolates this into the generated project's native `pre_start`
# migrator step, which is how a deploy's -mm / -nm / -a reach a hook that is
# otherwise static in the compose file.
MIGRATOR_FLAGS_ENV = "DLUX_MIGRATOR_FLAGS"
DEFAULT_MIGRATOR_SERVICE = "web"
SUPERVISOR_MODULE = "dlux.updater.supervisor"
SUPERVISED_ONE_SHOT_PREFIX = ("python", "-m", SUPERVISOR_MODULE, "--no-watch", "--")
DEFAULT_MIGRATOR_COMMAND = (
    "python -m dlux.updater.supervisor --no-watch -- python manage.py migrator"
)
ENV_NAME_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
