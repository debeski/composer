"""The argument parsers of every composer command."""

from .agent import (
    parse_agent_check_args, parse_agent_off_args, parse_agent_restart_args, parse_agent_update_args,
    parse_enable_agent_args, parse_enable_executor_args,
)
from .check import parse_check_args
from .resident_roles import parse_agent_args, parse_executor_args, parse_watch_args
from .services import parse_log_args, parse_migrate_args, parse_restart_args, parse_run_args, parse_stop_args
from .start import parse_args, parse_pre_check_args
from .updates import parse_pull_args, parse_update_args, parse_update_self_args, update_self_options

__all__ = [
    "parse_agent_args", "parse_agent_check_args", "parse_agent_off_args", "parse_agent_restart_args",
    "parse_agent_update_args", "parse_args", "parse_check_args", "parse_enable_agent_args",
    "parse_enable_executor_args", "parse_executor_args", "parse_log_args", "parse_migrate_args", "parse_pre_check_args",
    "parse_pull_args", "parse_restart_args", "parse_run_args", "parse_stop_args", "parse_update_args",
    "parse_update_self_args", "parse_watch_args", "update_self_options",
]
