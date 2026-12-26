"""The questions ``check --fix`` asks an operator at a terminal, and the summary it ends with.

Some findings are the operator's choice, not a defect Composer can repair alone:
which front proxies Caddy trusts (``DLUX_FRONT_PROXY``), which updates the app may
request (``DLUX_UPDATE_POLICY``), whether Redis keeps an append-only file. With a
terminal on stdin and without ``-y`` / ``COMPOSER_ASSUME_YES``, ``check --fix``
asks each as a short question whose default is the recommended answer. Anything
else (a script, the resident pair, an Operations panel apply, ``--json``) is never
asked and keeps the WARN with its advice. A skipped question changes nothing.

An answer that sets a value is written to the secrets file like the stamp
repair: only that line changes (added at the end when it is missing), through a
new 0600 file renamed over it with its owner and line endings, and it is never
copied, so no second copy of the secrets outlives their rotation.
"""

from .credential_questions import (
    ADMIN_KEY, admin_pass_unset, ADMIN_WHY, ask_admin_pass, ask_dlux_key, DLUX_KEY, show_new_dlux_key,
)
from .prompting import ask, ASK_AGAIN, ask_text, interactive, question_timeout, QUESTION_TIMEOUT_ENV, timed_input
from .run_summary import next_command, print_summary, summary
from .secret_lines import secret_values, set_secret_values
from .stack_choices import ask_front_proxy, ask_redis, ask_update_policy

__all__ = [
    "ADMIN_KEY", "admin_pass_unset", "ADMIN_WHY", "ask", "ask_admin_pass", "ASK_AGAIN", "ask_dlux_key",
    "ask_front_proxy", "ask_redis", "ask_text", "ask_update_policy", "DLUX_KEY", "interactive", "next_command",
    "print_summary", "question_timeout", "QUESTION_TIMEOUT_ENV", "secret_values", "set_secret_values",
    "show_new_dlux_key", "summary", "timed_input",
]
