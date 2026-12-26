"""The command: value of the redis service in the Compose text, read without a YAML library and written back in the file's own style."""

from __future__ import annotations

import json
import re
import shlex
from typing import List, Sequence, Tuple, Union

from ..worker_migration import _KEY, _span, _split_block, WorkerMigrationError
from .redis_command import AOF, classify, command_tokens, rdb_tokens, RedisPersistenceError, SERVICE, stops_writing

_PLAIN = re.compile(r"^[A-Za-z/_.-][A-Za-z0-9_./:=@+-]*$")
_YAML_WORDS = {"yes", "no", "y", "n", "true", "false", "on", "off", "null", "~"}


# --- The Compose file -----------------------------------------------------------


def _quote(token: str) -> str:
    if _PLAIN.fullmatch(token) and token.lower() not in _YAML_WORDS:
        return token
    return json.dumps(token, ensure_ascii=False)


def _render(style: str, key_line: str, body: List[str], tokens: Sequence[str]) -> str:
    prefix = key_line[: key_line.index("command:")] + "command:"
    if style == "flow":
        return f"{prefix} [" + ", ".join(json.dumps(token, ensure_ascii=False) for token in tokens) + "]\n"
    if style == "string":
        text = shlex.join(tokens)
        quoted = key_line.split("command:", 1)[1].lstrip()[:1] in ("'", '"')
        return f"{prefix} {json.dumps(text) if quoted or ': ' in text or ' #' in text else text}\n"
    item = next((line for line in body[1:] if line.lstrip().startswith("-")), "      - ")
    indent = item[: len(item) - len(item.lstrip())]
    return f"{prefix}\n" + "".join(f"{indent}- {_quote(token)}\n" for token in tokens)


def _scalar(text: str) -> Tuple[str, str]:
    """``(value, rest)`` for one YAML scalar at the start of ``text``: quoted or plain."""
    text = text.lstrip()
    if text.startswith('"'):
        index, escaped = 1, False
        while index < len(text):
            char = text[index]
            if escaped:
                escaped = False
            elif char == "\\":
                escaped = True
            elif char == '"':
                return json.loads(text[: index + 1]), text[index + 1:]
            index += 1
        raise ValueError("an unterminated double-quoted string")
    if text.startswith("'"):
        index, out = 1, []
        while index < len(text):
            if text[index] == "'":
                if text[index + 1: index + 2] == "'":
                    out.append("'")
                    index += 2
                    continue
                return "".join(out), text[index + 1:]
            out.append(text[index])
            index += 1
        raise ValueError("an unterminated single-quoted string")
    return text, ""


def _strip_comment(text: str) -> str:
    match = re.search(r"(^|\s)#", text)
    return text[: match.start()].rstrip() if match else text.rstrip()


def _folded(lines: Sequence[str]) -> str:
    """A plain string written over one or more lines, as YAML folds it into one."""
    parts: List[str] = []
    ended = False
    for line in lines:
        text = _strip_comment(line)
        if ended and text:
            raise ValueError("a comment inside it")
        ended = ended or text != line
        parts.append(text)
    return " ".join(part for part in parts if part)


def parse_command(body: Sequence[str]) -> Union[str, List[str]]:
    """The ``command:`` value of a Compose service, without a YAML library.

    ``body`` starts with the ``command:`` line. Compose files write it as a flow
    list (``["redis-server", "--appendonly", "yes"]``, on one or more lines), a
    block list (``- redis-server`` items), a plain string (on one or more
    lines) or a quoted one; anything else (block scalars, anchors, nested values, a
    comment inside a flow list) raises ``ValueError``. Every item comes back as a
    string, as YAML's base loader reads it.
    """
    after_key = body[0].split("command:", 1)[1].strip()
    if after_key.startswith(("|", ">", "&", "*", "!")):
        raise ValueError(f"an unsupported YAML form after 'command:' ({after_key[:1]})")
    if after_key.startswith("["):
        text = " ".join([after_key[1:]] + [line.strip() for line in body[1:]])
        items: List[str] = []
        while True:
            text = text.lstrip()
            if text.startswith("]"):
                return items
            if text.startswith(("'", '"')):
                value, text = _scalar(text)
            else:
                match = re.match(r"([^,\]]*)", text)
                value, text = match.group(1).strip(), text[match.end():]
                if _strip_comment(value) != value:
                    raise ValueError("a comment inside it")
                if not value:
                    raise ValueError("an empty item in the flow list")
            items.append(value)
            text = text.lstrip()
            if text.startswith(","):
                text = text[1:]
            elif not text.startswith("]"):
                raise ValueError("a flow list without its closing ']'")
    if after_key and not after_key.startswith("#"):
        if not after_key.startswith(("'", '"')):
            return _folded([after_key] + [line.strip() for line in body[1:]])
        value, rest = _scalar(after_key)
        if rest.strip() and not rest.strip().startswith("#"):
            raise ValueError("text after the quoted command")
        return value
    items = []
    for line in body[1:]:
        content = line.strip()
        if not content or content.startswith("#"):
            continue
        if not content.startswith("- ") and content != "-":
            raise ValueError(f"an unexpected line in the command list: {content[:40]!r}")
        item = content[1:].strip()
        if item.startswith(("'", '"')):
            value, rest = _scalar(item)
            if rest.strip() and not rest.strip().startswith("#"):
                raise ValueError("text after a quoted list item")
        else:
            value = _strip_comment(item)
        items.append(value)
    if not items:
        raise ValueError("an empty command")
    return items


def rewrite_block(block: str) -> str:
    """One ``redis`` service block with its command on RDB snapshots, or the block unchanged."""
    try:
        header, entries, trailer = _split_block(block)
    except WorkerMigrationError as exc:
        raise RedisPersistenceError(f"Composer cannot edit the redis service's layout ({exc}).") from exc
    entry = next((item for item in entries if item[0] == "command"), None)
    if entry is None:
        return block
    lines = entry[1].splitlines(keepends=True)
    key_index = next(index for index, line in enumerate(lines) if _KEY.match(line))
    body = lines[key_index:]
    try:
        value = parse_command(body)
    except ValueError as exc:
        raise RedisPersistenceError(f"Composer cannot read the redis command ({exc}).") from exc
    tokens = command_tokens(value)
    if classify(tokens) != AOF and not stops_writing(tokens):
        return block
    after_key = body[0].split("command:", 1)[1].strip()
    style = "string" if isinstance(value, str) else ("flow" if after_key.startswith("[") else "block")
    entry[1] = "".join(lines[:key_index]) + _render(style, body[0], body, rdb_tokens(tokens))
    return header + "".join(text for _key, text in entries) + trailer


def _has_aof(text: str) -> bool:
    span = _span(text, SERVICE)
    if span is None:
        return False
    _header, entries, _trailer = _split_block(text[span[0]:span[1]])
    lines = next(body for key, body in entries if key == "command").splitlines(keepends=True)
    return classify(parse_command(lines[next(i for i, line in enumerate(lines) if _KEY.match(line)):])) == AOF
