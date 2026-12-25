"""What the Compose files say before Docker reads them: the address, the debug switch, and the variables they need from outside."""

import os
import re
from pathlib import Path
from typing import Set

from .safe_files import read_stack_text

# ${VAR}, ${VAR:-default}, ${VAR?err}, $VAR ...
_VAR_REF_RE = re.compile(r"\$\{([A-Za-z_]\w*)((?::?[-+?])[^}]*)?\}|\$([A-Za-z_]\w*)")
# `$$` is the compose escape for a literal `$` (e.g. `$$VAR` is a shell
# variable, not an interpolation). Collapse escapes before scanning for refs.
_ESCAPED_DOLLAR_RE = re.compile(r"\$\$")
# YAML line comment: a `#` at line start or preceded by whitespace through
# end of line. (`#` mid-token, e.g. `url#frag`, is not a comment.)
_COMMENT_RE = re.compile(r"(^|\s)#.*$", re.M)
# Entries in an `environment:` block — mapping (`KEY: value`) or list
# (`- KEY=value` / `- KEY`) form. Group 2 is the assigned value (if any).
_ENV_MAP_ENTRY_RE = re.compile(r"^([A-Za-z_]\w*)\s*:\s*(.*)$")
_ENV_LIST_ENTRY_RE = re.compile(r"^-\s*([A-Za-z_]\w*)\s*(?:=\s*(.*))?$")


class ConfigMixin:
    def extract_config(self):
        for file in self.active_compose_files:
            p = Path(file)
            if not p.exists():
                continue

            text = read_stack_text(p)
            if m := re.search(r"BASE_URL:\s*(.+)", text):
                self.app_url = self.resolve_compose_value(m.group(1).strip(" '\"")) or self.app_url
            if m := re.search(r"DEBUG_STATUS:\s*['\"]?(true|false)['\"]?", text, re.I):
                self.debug_mode = m.group(1).lower() == "true"

    def resolve_compose_value(self, raw: str) -> str:
        """``raw`` with its ``${VAR:-default}`` / ``${VAR-default}`` / ``${VAR}`` / ``$VAR``
        references resolved the way Compose would: the environment, then the
        secrets file ``./start.sh`` loads, then the reference's default. The
        banner showed ``${BASE_URL:-http://localhost}`` as written (R2-126).
        Only the referenced names are looked up; nothing is printed or kept.
        """
        values = None

        def lookup(name: str):
            nonlocal values
            if name in os.environ:
                return os.environ[name]
            if values is None:
                values = {}
                for candidate in getattr(self, "plaintext_env_candidates", lambda: [])()[:1]:
                    try:
                        values = self.parse_env_file(candidate)
                    except (OSError, ValueError):
                        values = {}
            return values.get(name)

        def substitute(match) -> str:
            name = match.group(1) or match.group(3)
            op = match.group(2) or ""
            value = lookup(name)
            if op.startswith(":-"):
                return value if value else op[2:]
            if op.startswith("-"):
                return value if value is not None else op[1:]
            if op.startswith(":+"):
                return op[2:] if value else ""
            if op.startswith("+"):
                return op[1:] if value is not None else ""
            return value or ""

        return _VAR_REF_RE.sub(substitute, _ESCAPED_DOLLAR_RE.sub("\x00", raw)).replace("\x00", "$").strip()

    def required_compose_vars(self) -> Set[str]:
        """Names of environment variables the active compose files reference and
        that must be supplied externally.

        Excludes: interpolations carrying their own fallback (``${VAR:-x}``,
        ``${VAR-x}``, ``${VAR:+x}``, ``${VAR+x}``); ``$$``-escaped shell
        variables (a literal ``$`` in compose); and any variable the compose
        already defines itself in an ``environment:`` block.
        """
        required: Set[str] = set()
        defined: Set[str] = set()
        for file in self.active_compose_files:
            p = Path(file)
            if not p.exists():
                continue
            text = read_stack_text(p)
            defined |= self._compose_env_keys(text)
            scannable = _ESCAPED_DOLLAR_RE.sub("", _COMMENT_RE.sub(r"\1", text))
            for braced, op, bare in _VAR_REF_RE.findall(scannable):
                name = braced or bare
                if not name:
                    continue
                if op:
                    sign = op[1] if op[0] == ":" else op[0]
                    if sign in "-+":  # has default / alternate value -> optional
                        continue
                required.add(name)
        return required - defined

    @classmethod
    def _compose_env_keys(cls, text: str) -> Set[str]:
        """Variable names that an ``environment:`` block assigns a concrete
        literal value to (so the compose itself supplies them). Bare
        pass-throughs (``- KEY``) and interpolated values (``KEY: ${KEY}``)
        are not counted — those still need a value from elsewhere.
        """
        keys: Set[str] = set()
        lines = text.splitlines()
        i, n = 0, len(lines)
        while i < n:
            header = re.match(r"(\s*)environment:\s*$", lines[i])
            if not header:
                i += 1
                continue
            base_indent = len(header.group(1))
            i += 1
            while i < n:
                line = lines[i]
                if not line.strip() or line.lstrip().startswith("#"):
                    i += 1
                    continue
                indent = len(line) - len(line.lstrip())
                if indent <= base_indent:
                    break
                entry = line.strip()
                m = _ENV_LIST_ENTRY_RE.match(entry) or _ENV_MAP_ENTRY_RE.match(entry)
                if m and cls._is_literal_value(m.group(2)):
                    keys.add(m.group(1))
                i += 1
        return keys

    @staticmethod
    def _is_literal_value(value) -> bool:
        """True if an environment value is a concrete literal (non-empty and
        free of variable interpolation, ignoring ``$$`` escapes)."""
        if not value:
            return False
        value = value.split(" #", 1)[0].strip()  # drop inline comment
        if not value:
            return False
        return "$" not in _ESCAPED_DOLLAR_RE.sub("", value)
