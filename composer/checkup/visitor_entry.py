"""How visitors reach Caddy: HTTPS, the address its ports listen on, and the front proxies it takes a client address from."""

from pathlib import Path
from typing import Any, Dict, Optional

from .. import edge, front_proxy, stack_files, stack_lifecycle
from ..safe_files import read_stack_text
from .findings import _result, FAIL, OK, WARN


class VisitorEntryMixin:
    """Findings about CADDY_HTTPS, CADDY_BIND and DLUX_FRONT_PROXY."""

    def _check_https(self) -> Optional[Dict[str, Any]]:
        """Does the stack serve what ``CADDY_HTTPS`` and ``CADDY_BIND`` ask for? None while neither is set."""
        name = "https"
        environment = self._compose_env_with_secrets()
        choice = edge.read(environment)
        if not choice["wanted"] and not choice["problems"]:
            return None
        if choice["problems"]:
            wrong = " and ".join(sorted({problem.split("=")[0].split(" ")[0] for problem in choice["problems"]}))
            return _result(
                FAIL, name, "The secrets file has a value Caddy or Compose cannot use: " + "; ".join(choice["problems"]) + ".",
                **stack_files.advise({
                    "fix": "Correct it in the secrets file, then run './start.sh check --fix'.",
                    "manual": f"correct {wrong} in the secrets file",
                }, f"correct {wrong} in {stack_files.SETTINGS}"),
            )
        state = edge.inspect(Path("."), self._maintenance_compose_files(), environment)
        asked = []
        if choice["secure"]:
            asked.append(f"HTTPS ended by Caddy ({edge.HTTPS}={choice['https']})")
        if choice["bind"]:
            asked.append(f"ports on {choice['bind']} only ({edge.BIND})")
        what = " and ".join(asked)
        if state["blocked"]:
            return _result(
                WARN, name, f"The secrets file asks for {what}, and this stack does not do it: {state['blocked']}",
                fix="Copy the caddy service and the global block of .proxy/Caddyfile from a fresh 'python -m dlux "
                "startproject', then run './start.sh'.",
                manual="set up Caddy for " + what + " by hand (docs/check.md, https)",
            )
        if state["files"]:
            return _result(
                WARN, name, f"The secrets file asks for {what}, and {', '.join(state['files'])} "
                f"do{'es' if len(state['files']) == 1 else ''} not do it yet.",
                fix="Run './start.sh check --fix'"
                + (": port 443 of this server must be free." if choice["secure"] else "."),
            )
        if choice["bind"]:
            with self._deployment_environment():
                model = self.compose_config_json()
            if not model:
                return _result(
                    WARN, name, f"The secrets file asks for {what}; which addresses the ports listen on cannot be read "
                    "while Compose does not read the stack's files.",
                    fix="Correct the Compose files first, then run './start.sh check'.",
                )
            wide = edge.unbound_ports(model, choice["bind"])
            if wide:
                one = len(wide) == 1
                return _result(
                    WARN, name,
                    f"The secrets file asks for {what}, and caddy also publishes port{'' if one else 's'} "
                    f"{stack_lifecycle.join(wide)} on other addresses of this server.",
                    fix=f"In the caddy service, begin {'that port line' if one else 'those port lines'} with "
                    f'"${{{edge.BIND}:+${{{edge.BIND}}}:}}" as the generated lines do, then run \'./start.sh\'.',
                    manual=f"publish caddy's port{'' if one else 's'} {stack_lifecycle.join(wide)} on {choice['bind']} only",
                )
        base = str(environment.get("BASE_URL") or "").strip().strip("'\"")
        if choice["secure"] and not base.startswith("https://"):
            return _result(
                WARN, name, f"Caddy serves https, and BASE_URL is {base or 'not set'}: links in emails and sign-ins lead "
                "to the wrong address.",
                **stack_files.advise({
                    "fix": "Set BASE_URL to the https address in the secrets file, add it to ALLOWED_URLS and its "
                    "hostname to ALLOWED_HOSTS, then run './start.sh'.",
                    "manual": "set BASE_URL, ALLOWED_URLS and ALLOWED_HOSTS to the https address",
                }, f"set BASE_URL to the https address in {stack_files.SETTINGS}, add it to ALLOWED_URLS and its hostname "
                   "to ALLOWED_HOSTS"),
            )
        return _result(OK, name, f"The stack has {what}.")

    def _check_front_proxy(self) -> Dict[str, Any]:
        """Which front proxies may Caddy take a client address from (``DLUX_FRONT_PROXY``)?"""
        name = "front-proxy"
        choice = edge.read(self._compose_env_with_secrets())
        if choice["secure"] and not choice["problems"]:
            switched = front_proxy.CADDYFILE.is_file() and edge.classify_caddyfile(
                read_stack_text(front_proxy.CADDYFILE)) == "switch"
            if switched and not front_proxy.read_setting(Path("."), self.build_compose_env())["value"]:
                return _result(OK, name, "HTTPS ends in this Caddy, so it takes no client address from another proxy.")
        try:
            state = front_proxy.inspect(Path("."), self._maintenance_compose_files(), self.build_compose_env())
        except OSError as exc:
            return _result(WARN, name, f"Could not read the proxy configuration: {exc}")
        caddyfile = str(front_proxy.CADDYFILE)
        compose = state["compose_file"] or "compose.yml"
        where = state["source"]
        secrets = state["secrets"]
        if state["compose"] == front_proxy.NO_SERVICE:
            return _result(OK, name, "No caddy service in this stack; Composer manages Caddy's trusted front proxies only.")
        if state["caddyfile"] == front_proxy.MISSING:
            return _result(OK, name, f"No {caddyfile}; Composer manages the generated Caddyfile's trusted front proxies only.")
        if state["caddyfile"] == front_proxy.CUSTOM:
            return _result(OK, name, f"Caddy's trusted_proxies in {caddyfile} is custom, not managed by Composer.")
        if state["caddyfile"] == front_proxy.NONE:
            return _result(
                OK, name, f"{caddyfile} sets no trusted_proxies, so Caddy trusts no front proxy (custom, not managed by Composer)."
            )
        pending = []
        if state["caddyfile"] == front_proxy.LEGACY:
            pending.append(f"{caddyfile} does not read " + ("it" if state["set"] else "DLUX_FRONT_PROXY"))
        if state["compose"] == front_proxy.ABSENT:
            pending.append(f"{compose} does not pass it to caddy")
        if state["set"] and state["quoted"]:
            return _result(
                FAIL,
                name,
                f"DLUX_FRONT_PROXY in {where} is in quotes. './start.sh' passes the quotes to Caddy as part of "
                "the value, and Caddy does not start with a quoted list"
                + (" once it reads the variable." if pending else "."),
                **stack_files.advise({
                    "fix": "Remove the quotes and separate the entries with spaces "
                    "(DLUX_FRONT_PROXY=10.0.0.5 192.168.10.0/24).",
                }, f"remove the quotes around DLUX_FRONT_PROXY in {stack_files.SETTINGS} and separate the entries with "
                   "spaces"),
            )
        if state["invalid"]:
            commas = any("," in entry for entry in state["invalid"])
            return _result(
                FAIL,
                name,
                f"DLUX_FRONT_PROXY in {where} has entries that are not an IP address, a CIDR range or "
                f"private_ranges: {', '.join(state['invalid'])}. "
                + ("Caddy would not start with them once it reads the variable." if pending
                   else "Caddy does not start with them."),
                **stack_files.advise({
                    "fix": "List the front proxy's addresses or ranges separated by spaces"
                    + (", not commas" if commas else "")
                    + " (DLUX_FRONT_PROXY=10.0.0.5 192.168.10.0/24), set it to private_ranges, or leave it empty "
                    "to trust no proxy.",
                }, f"correct DLUX_FRONT_PROXY in {stack_files.SETTINGS}: the front proxy's addresses or ranges separated "
                   f"by spaces{', not commas' if commas else ''}, private_ranges, or empty to trust no proxy"),
            )
        if pending:
            if state["set"]:
                message = (
                    f"DLUX_FRONT_PROXY is set in {where}, but " + " and ".join(pending)
                    + ", so Caddy still trusts forwarded client addresses from every private network."
                )
            else:
                message = (
                    "Caddy trusts forwarded client addresses (X-Forwarded-For) from every private network, and "
                    "the trusted front proxies cannot be chosen yet: " + " and ".join(pending) + "."
                )
            steps = []
            if state["files"]:
                steps.append(
                    f"Run './start.sh check --fix' so Caddy reads DLUX_FRONT_PROXY from {secrets} "
                    "(left unset, it keeps trusting every private network)."
                )
            if state["unsupported"]:
                steps.append(
                    f'Add DLUX_FRONT_PROXY: "{front_proxy.COMPOSE_VALUE}" to the caddy service\'s environment '
                    f"in {compose} by hand: {state['unsupported']}"
                )
            return _result(WARN, name, message, fix=" ".join(steps))
        if state["compose"] == front_proxy.CUSTOM:
            return _result(
                OK, name, f"{compose} gives caddy its own DLUX_FRONT_PROXY value (custom, not managed by Composer)."
            )
        if not state["set"]:
            return _result(
                WARN,
                name,
                "Caddy trusts forwarded client addresses (X-Forwarded-For) from every private network, so a "
                "client on a private network that reaches Caddy directly can choose the address DjangoLux "
                "records (login lockout, audit log).",
                **stack_files.advise({
                    "fix": f"Set DLUX_FRONT_PROXY in {secrets} to the front proxy's address(es), space-separated "
                    "(DLUX_FRONT_PROXY=10.0.0.5), set it empty (DLUX_FRONT_PROXY=) if users reach this server "
                    "directly, or set it to private_ranges to keep this on purpose. Without a setting, firewall "
                    f"the server so only the front proxy reaches Caddy's published port {state['port']}. Apply a "
                    f"changed {secrets} with './start.sh', which recreates caddy.",
                }, f"set DLUX_FRONT_PROXY in {stack_files.SETTINGS} to the front proxy's address(es), space-separated, "
                   "empty if users reach this server directly, or private_ranges to keep this on purpose"),
            )
        ranges = list(dict.fromkeys(state["ranges"]))
        if not ranges:
            return _result(
                OK, name, f"Caddy trusts no proxy (DLUX_FRONT_PROXY is empty in {where}): it records the address "
                "that connects to it."
            )
        if ranges == [front_proxy.PRIVATE_RANGES]:
            return _result(
                OK, name, "Caddy trusts forwarded client addresses from every private network "
                f"(DLUX_FRONT_PROXY=private_ranges in {where}), a deliberate choice."
            )
        named = ["every private network" if entry == front_proxy.PRIVATE_RANGES else entry for entry in ranges]
        return _result(
            OK, name, f"Caddy trusts forwarded client addresses only from {', '.join(named)} "
            f"(DLUX_FRONT_PROXY in {where})."
        )
