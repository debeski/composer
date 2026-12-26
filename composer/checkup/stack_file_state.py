"""The state of the stack files themselves: schema stamps, owner, encoding and line endings, and giving root-owned ones back to the project folder's owner."""

from pathlib import Path
from typing import Any, Dict, Optional

from .. import safe_files, stack_layout, stack_owner, worker_migration
from ..safe_files import read_stack_text
from ..stack_schema import collect_all_stamps, has_env_stamp, invalid_env_stamps, mixed_line_endings, read_stamps
from .findings import _result, FAIL, OK, WARN


class StackFileStateMixin:
    """Findings about stamps, ownership, encoding and line endings of the stack files."""

    def _check_stack_schema(self) -> Dict[str, Any]:
        """Do the generated stack files agree on the stack contract schema?

        Every stamp in every file is read. compose.yml's ``DLUX_STACK_SCHEMA`` is
        the value DjangoLux reads at runtime, so compose.yml stamps that disagree
        with each other (a half restamp) FAIL; other disagreements WARN. Whether
        the schema is the one the running DjangoLux expects is the app's
        `stack.schema` doctor check, relayed by `--deep`.
        """
        compose = next(
            (c for c in (self.compose_file, "compose.yml", "docker-compose.yml") if c and Path(c).is_file()),
            "compose.yml",
        )
        secrets = [str(c) for c in self.plaintext_env_candidates()[:1]]
        self._invalid_compose_stamp = []
        try:
            compose_text = Path(compose).read_text(encoding="utf-8", errors="replace")
        except OSError:
            compose_text = ""
        invalid = invalid_env_stamps(compose_text, stack_layout.NEWEST_KNOWN)
        if invalid:
            self._invalid_compose_stamp = invalid
            schema, why = stack_layout.layout_schema(Path("."), self._maintenance_compose_files())
            values = ", ".join(f'"{value}"' for value in dict.fromkeys(invalid))
            if all(value.isdigit() and 0 < int(value) - stack_layout.NEWEST_KNOWN <= 10 for value in invalid):
                return _result(
                    FAIL, "stack-schema",
                    f"{compose} is on stack schema {values}, and this Composer knows schemas up to "
                    f"{stack_layout.NEWEST_KNOWN}: a newer Composer brought it there.",
                    fix="Update this Composer ('./start.sh update self') and leave DLUX_STACK_SCHEMA as it is.",
                    manual="update Composer ('./start.sh update self'); do not change DLUX_STACK_SCHEMA",
                )
            target = (
                f'DLUX_STACK_SCHEMA: "{schema}", the schema its files follow' if schema is not None
                else f"the schema the stack follows ({why})"
            )
            return _result(
                FAIL,
                "stack-schema",
                f"{compose} sets DLUX_STACK_SCHEMA to {values}, which is not a stack schema (1 to "
                f"{stack_layout.NEWEST_KNOWN}). DjangoLux reads that value at runtime, and Composer's own "
                "schema gates cannot judge it.",
                fix=f"Set it by hand to {target}; 'check --fix' does not guess it.",
                manual=f"set DLUX_STACK_SCHEMA in {compose} by hand to {target}",
            )
        stamps = collect_all_stamps(".", compose, secrets)
        stamped = {path: found for path, found in stamps.items() if found}
        if not stamped:
            return _result(
                OK,
                "stack-schema",
                "Stack files carry no schema stamp; they predate DjangoLux stack schema stamping.",
            )
        split = {path: found for path, found in stamped.items() if len(set(found)) > 1}
        if split:
            schema, why = stack_layout.layout_schema(Path("."), self._maintenance_compose_files())
            listed = "; ".join(
                f"{path} says " + " and ".join(str(value) for value in dict.fromkeys(found))
                for path, found in sorted(split.items())
            )
            if schema is None:
                fix = f"Restamp them by hand to the schema the stack follows ({why})."
            else:
                fix = f"Run './start.sh check --fix' to restamp them {schema}, the schema the stack's files follow."
            if compose in split:
                return _result(
                    FAIL,
                    "stack-schema",
                    f"A file's own schema stamps disagree ({listed}), left by a restamp that changed only "
                    f"some of them. DjangoLux reads DLUX_STACK_SCHEMA from {compose}, so it runs the stack "
                    "as the schema that value names.",
                    fix=fix,
                )
            return _result(WARN, "stack-schema", f"A file's own schema stamps disagree ({listed}).", fix=fix)
        lowest = {path: min(found) for path, found in stamped.items()}
        schemas = sorted(set(lowest.values()))
        if len(schemas) > 1:
            by_schema = "; ".join(
                f"{schema}: " + ", ".join(sorted(p for p, s in lowest.items() if s == schema))
                for schema in schemas
            )
            behind = sorted(path for path, schema in lowest.items() if schema < schemas[-1])
            if behind == [worker_migration.DEV_OVERRIDE]:
                line = next(
                    (number for number, text in enumerate(read_stack_text(behind[0]).splitlines(), 1) if read_stamps(text)), 1)
                waits = stack_layout.dev_waits(Path("."))
                return _result(
                    WARN, "stack-schema",
                    f"{behind[0]}, which only './start.sh -d' uses, is stamped {schemas[0]} and the other files {schemas[-1]}"
                    + (": it still overrides celery and not worker." if waits else "."),
                    fix=("Run './start.sh -d check --fix': it gives worker the same override and restamps the file."
                         if waits else "Run './start.sh check --fix' to restamp it.")
                    + f" Where nobody develops, changing the {schemas[0]} in line {line} to {schemas[-1]} is enough.",
                    manual=f"change the stamp in {behind[0]} line {line} from {schemas[0]} to {schemas[-1]}",
                )
            return _result(
                WARN,
                "stack-schema",
                f"Stack files declare different stack schemas ({by_schema}).",
                fix="Bring the older files up to date using DjangoLux's docs/stack-schema.md, then restamp them.",
            )
        schema = schemas[0]
        if not stamps.get(compose):
            return _result(
                WARN,
                "stack-schema",
                f"Stack files declare schema {schema}, but {compose} carries no DLUX_STACK_SCHEMA.",
                fix=f'Add DLUX_STACK_SCHEMA: "{schema}" to the x-environment block of {compose}.',
            )
        try:
            env_stamped = has_env_stamp(Path(compose).read_text(encoding="utf-8", errors="replace"))
        except OSError:
            env_stamped = True
        if not env_stamped:
            return _result(
                WARN,
                "stack-schema",
                f"{compose} declares stack schema {schema} in a comment only; DjangoLux reads the "
                "DLUX_STACK_SCHEMA value, which it does not have.",
                fix=f'Add DLUX_STACK_SCHEMA: "{schema}" to the x-environment block of {compose}.',
            )
        unstamped = len(stamps) - len(stamped)
        note = f" {unstamped} other file(s) unstamped." if unstamped else ""
        return _result(OK, "stack-schema", f"{compose} declares stack schema {schema}.{note}")

    def _check_stack_owners(self) -> Optional[Dict[str, Any]]:
        """WARN on stack files owned by root in a project folder root does not own (``stack_owner``).

        Up to Composer 1.11.1 a rewrite by rename left the file root's, and a deploy
        user that owns the folder can no longer overwrite it. Nothing to report when
        the folder itself is root's.
        """
        owner = stack_owner.project_owner(".")
        if owner is None or owner[0] == 0:
            return None
        found = stack_owner.root_owned(".", extra=self._maintenance_compose_files())
        if not found:
            return _result(OK, "stack-file-owner", f"Stack files belong to the project folder's owner ({owner[0]}:{owner[1]}).")
        linked = stack_owner.hard_linked(found)
        note = (
            f" {stack_owner.describe(linked)} {'has' if len(linked) == 1 else 'have'} more than one hard link, so "
            "'check --fix' leaves " + ("it" if len(linked) == 1 else "them") + " alone."
        ) if linked else ""
        if stack_owner.can_heal():
            fix = (f"Run './start.sh check --fix': it gives them to {owner[0]}:{owner[1]} and changes nothing else.")
            manual = ""
        else:
            fix = (f"This Composer may not change owners (not root, or composer-executor, which has no CHOWN "
                   f"capability): run './start.sh check --fix' from the project folder, or "
                   f"'sudo chown -h {owner[0]}:{owner[1]}' on them.")
            manual = f"sudo chown -h {owner[0]}:{owner[1]} on the files stack-file-owner names"
        return _result(
            WARN,
            "stack-file-owner",
            f"{len(found)} stack file{'s are' if len(found) != 1 else ' is'} owned by root while the project folder "
            f"is owned by {owner[0]}:{owner[1]}: {stack_owner.describe(found)}. The folder's owner (a deploy user, "
            "say) cannot overwrite or move them. Composer up to 1.11.1 left files it wrote this way." + note,
            fix=fix,
            manual=manual,
        )

    def _check_file_encoding(self) -> Optional[Dict[str, Any]]:
        """Name a stack file with a byte that is not UTF-8, and its line: Compose refuses one, Caddy accepts it."""
        compose = self._maintenance_compose_files()
        wrong = {}
        for name in dict.fromkeys([
            *compose, "compose.dev.yml", ".proxy/Caddyfile", ".proxy/default.conf.template",
            *sorted(str(path) for path in Path(".proxy/sites").glob("*.caddy")),
        ]):
            try:
                line = safe_files.not_utf8_line(name) if Path(name).is_file() else 0
            except OSError:
                continue
            if line:
                wrong[name] = line
        if not wrong:
            return None
        named = ", ".join(f"{name} line {line}" for name, line in wrong.items())
        return _result(
            FAIL if set(wrong) & set(compose) else WARN,
            "file-encoding",
            f"{named}: a letter there is not UTF-8 (the file was saved in another encoding). "
            + ("Compose does not read such a file, and " if set(wrong) & set(compose) else "")
            + "'check --fix' does not change it.",
            fix="Save the file as UTF-8 in your editor, or type that letter again, then run './start.sh check'.",
            manual=f"save {', '.join(wrong)} as UTF-8",
        )

    def _check_line_endings(self) -> Optional[Dict[str, Any]]:
        """WARN on a stack file that mixes line endings; ``check --fix`` then leaves the files alone."""
        files = list(dict.fromkeys([
            *self._maintenance_compose_files(), "compose.dev.yml", ".proxy/Caddyfile", ".proxy/default.conf.template",
        ]))
        mixed = [name for name in files if Path(name).is_file() and mixed_line_endings(Path(name))]
        self._mixed_endings = mixed
        if not mixed:
            return None
        one = len(mixed) == 1
        return _result(
            WARN,
            "line-endings",
            f"{', '.join(mixed)} mix{'es' if one else ''} LF, CRLF or CR line endings. 'check --fix' changes no stack "
            "file while one does: a rewrite writes one ending for the whole file, so every line of the other kind "
            "would show as changed.",
            fix="Convert " + ("it" if one else "them") + " to one style by hand (for example 'dos2unix "
            + " ".join(mixed) + "', or your editor's line-ending setting), then run './start.sh check --fix'.",
            manual=f"convert {' '.join(mixed)} to one line-ending style by hand, then ./start.sh check --fix",
        )

    def _heal_stack_owners(self, entries) -> Dict[str, Any]:
        """``fix:stack-file-owner``: give the root-owned stack files back to the project folder's owner."""
        owner = stack_owner.project_owner(".")
        healed, skipped = stack_owner.heal(".", entries)
        to = f"{owner[0]}:{owner[1]}" if owner else "the project folder's owner"
        message = (f"Gave {len(healed)} stack file{'s' if len(healed) != 1 else ''} back to {to}"
                   + (f": {', '.join(healed[:6])}{' and more' if len(healed) > 6 else ''}" if healed else "") + ".")
        if skipped:
            return _result(
                WARN, "fix:stack-file-owner" if healed else "stack-file-owner",
                message + f" Left alone: {', '.join(skipped)}.",
                manual=f"sudo chown -h {to} on the files stack-file-owner left alone",
            )
        return _result(OK, "fix:stack-file-owner", message)
