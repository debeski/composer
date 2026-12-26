"""The org.dlux labels on the project's services: the migrator Composer runs after a start, and which services may be restarted from outside."""

import json
import re
import shlex
from typing import Dict, Optional

from ..constants import DEFAULT_MIGRATOR_COMMAND, POST_START_LABEL
from .compose_blocks import _block_bodies, _service_block_span, _service_names

RESTART_LABELS = {
    "web": "safe",
    "worker": "safe",
    "celery": "safe",
    "smtp-relay": "safe",
    "ocr": "safe",
    "caddy": "safe",
    "nginx": "safe",
    "db": "protected",
    "database": "protected",
    "postgres": "protected",
    "postgresql": "protected",
    "redis": "protected",
    "docker-socket-proxy": "protected",
    "composer-agent": "protected",
    "composer-executor": "protected",
    "composer-updater": "protected",
    "dlux-updater": "protected",
}


def _post_start_blocks(contents: str) -> Dict[str, tuple[str, str]]:
    """Map service -> (raw post_start block, single command) for native hooks.

    Services whose hook holds anything other than exactly one ``- command:``
    entry are left out; those are not the generated shape and are not safe to
    fold into a single label.
    """
    match = re.search(r"(?ms)^services:\s*\n(.*?)(?=^volumes:\s*$|^networks:\s*$|\Z)", contents)
    if not match:
        return {}
    found: Dict[str, tuple[str, str]] = {}
    for service, body in _block_bodies(match.group(1)).items():
        # MULTILINE only: DOTALL here would let `.*` run past the end of the
        # hook and swallow the rest of the service body.
        block = re.search(r"(?m)^    post_start:[ \t]*\n(?:^(?:      .*)?\n)*", body)
        if not block:
            continue
        lines = [line for line in block.group(0).splitlines()[1:] if line.strip() and not line.strip().startswith("#")]
        # One line is one hook with a command and nothing else: a label cannot hold its user or environment.
        entry = re.fullmatch(r"      -[ \t]+command:[ \t]+(\S.*?)[ \t]*", lines[0]) if len(lines) == 1 else None
        command = _label_command(entry.group(1)) if entry else None
        if command is None:
            continue
        found[service] = (block.group(0), command)
    return found


def _label_command(written: str) -> Optional[str]:
    """A hook's command as the text of a double-quoted label, or None when it is written in a way not read here."""
    try:
        if written.startswith("["):
            words = json.loads(written)
            if not words or not all(isinstance(word, str) for word in words):
                return None
            command = shlex.join(words)
        elif written.startswith('"'):
            command = json.loads(written)
        elif written.startswith("'"):
            if not re.fullmatch(r"'(?:[^']|'')*'", written):
                return None
            command = written[1:-1].replace("''", "'")
        elif written[0] in "|>&*!#{%@`":
            return None
        else:
            command = re.split(r"[ \t]#", written)[0].rstrip()
    except ValueError:
        return None
    return command.replace("\\", "\\\\").replace('"', '\\"')


def _label_line(block: str, name: str, value: str) -> str:
    """The line that adds a label to the service in ``block``, in the form its labels have: a list or a mapping."""
    item = re.search(r"(?m)^    labels:\n(?:[ \t]*(?:#.*)?\n)*( *)- ", block)
    return f'{item.group(1)}- "{name}={value}"\n' if item else f'      {name}: "{value}"\n'


def _transform_post_start_to_label(contents: str, project_slug: str) -> str:
    """Replace native Compose ``post_start`` hooks with the composer label.

    Compose runs a native hook itself, on container start, without composer's
    flags — while composer separately execs the same command after health with
    them. Two migrators overlap, one clearing staticfiles under the other. The
    label removes Compose as a runner and leaves composer the only one.
    """
    blocks = _post_start_blocks(contents)
    if not blocks:
        # Existing DLUX updater projects can have neither declaration: the
        # updater was enabled before the label contract existed, and its
        # surgical upgrade path never revisited the web service. This topology
        # is specific enough to install the standard DLUX migrator safely.
        if (
            "  dlux-updater:\n" not in contents
            or "  web:\n" not in contents
            or POST_START_LABEL in contents
        ):
            return contents
        body_match = re.search(
            r"(?ms)^  web:[ \t]*\n.*?(?=^  [A-Za-z0-9_-]+:[ \t]*$|^volumes:[ \t]*$|^networks:[ \t]*$|\Z)",
            contents,
        )
        if not body_match:
            return contents
        body = body_match.group(0)
        if re.search(r"(?m)^    post_start:", body):
            # A hook that is not read here still runs: a label beside it would be a second runner.
            return contents
        command = DEFAULT_MIGRATOR_COMMAND
        updater_module = re.search(
            r"\b(?:tools\.dlux_runtime_supervisor|dlux\.updater\.supervisor)\b",
            contents,
        )
        if updater_module:
            command = command.replace("dlux.updater.supervisor", updater_module.group(0))
        label_line = _label_line(body, POST_START_LABEL, command)
        if "    labels:\n" in body:
            updated_body = body.replace("    labels:\n", "    labels:\n" + label_line, 1)
        else:
            updated_body = body.replace("  web:\n", "  web:\n    labels:\n" + label_line, 1)
        return contents[: body_match.start()] + updated_body + contents[body_match.end() :]
    updated = contents
    for service, (block, command) in blocks.items():
        if f"{POST_START_LABEL}:" in block:
            continue
        body_match = re.search(
            rf"(?ms)^  {re.escape(service)}:[ \t]*\n.*?(?=^  [A-Za-z0-9_-]+:[ \t]*$|\Z)", updated
        )
        if not body_match:
            continue
        body = body_match.group(0)
        if POST_START_LABEL in body:
            continue
        stripped = body.replace(block, "", 1)
        label_line = _label_line(stripped, POST_START_LABEL, command)
        if "    labels:\n" in stripped:
            stripped = stripped.replace("    labels:\n", "    labels:\n" + label_line, 1)
        else:
            stripped = stripped.replace(
                f"  {service}:\n", f"  {service}:\n    labels:\n" + label_line, 1
            )
        updated = updated[: body_match.start()] + stripped + updated[body_match.end() :]
    return updated


def _ensure_restart_labels(contents: str, project_slug: str) -> str:
    updated = contents
    spans = []
    for service in _service_names(contents):
        if service not in RESTART_LABELS:
            continue
        span = _service_block_span(contents, service)
        if span is not None:
            spans.append((span[0], span[1], service))
    for start, end, service in sorted(spans, reverse=True):
        block = updated[start:end]
        if "org.dlux.restart" in block:
            continue
        label_line = _label_line(block, "org.dlux.restart", RESTART_LABELS[service])
        if "    labels:\n" in block:
            rewritten = block.replace("    labels:\n", "    labels:\n" + label_line, 1)
        else:
            rewritten = block.replace(
                f"  {service}:\n",
                f"  {service}:\n    labels:\n{label_line}",
                1,
            )
        updated = updated[:start] + rewritten + updated[end:]
    return updated
