"""``docker compose config --format json`` without Docker: enough of it to resolve a test stack."""

import json
import re
from pathlib import Path
from types import SimpleNamespace

import yaml

_REFERENCE = re.compile(r"\$\$|\$\{([A-Za-z_]\w*)(?:(:?[-+?])([^{}]*(?:\{[^{}]*\}[^{}]*)*))?\}|\$([A-Za-z_]\w*)")


class _Loader(yaml.SafeLoader):
    pass


def _mapping(loader, node, deep=False):
    keys = [key.value for key, _value in node.value if key.tag != "tag:yaml.org,2002:merge"]
    if len(keys) != len(set(keys)):
        raise yaml.YAMLError("mapping key already defined")
    loader.flatten_mapping(node)
    return yaml.SafeLoader.construct_mapping(loader, node, deep=True)


def _override(loader, _suffix, node):
    if isinstance(node, yaml.ScalarNode):
        return None
    return loader.construct_sequence(node, deep=True) if isinstance(node, yaml.SequenceNode) else _mapping(loader, node)


_Loader.add_constructor("tag:yaml.org,2002:map", _mapping)
_Loader.add_multi_constructor("!", _override)


def interpolate(text, environ):
    def value(match):
        if match.group(0) == "$$":
            return "$"
        name, operator, other = match.group(1) or match.group(4), match.group(2) or "", match.group(3) or ""
        found = environ.get(name)
        given = bool(found) if operator.startswith(":") else found is not None
        if operator.endswith("-"):
            return found if given else interpolate(other, environ)
        if operator.endswith("+"):
            return interpolate(other, environ) if given else ""
        return found or ""

    return _REFERENCE.sub(value, text)


def _resolve(value, environ):
    if isinstance(value, dict):
        return {str(key): _resolve(item, environ) for key, item in value.items()}
    if isinstance(value, list):
        return [_resolve(item, environ) for item in value]
    return interpolate(value, environ) if isinstance(value, str) else value


def _service(body, environ):
    body = dict(body or {})
    variables = body.get("environment")
    if isinstance(variables, list):
        body["environment"] = {
            str(item).partition("=")[0]: str(item).partition("=")[2] if "=" in str(item) else environ.get(str(item))
            for item in variables
        }
    if isinstance(body.get("labels"), list):
        body["labels"] = {str(item).partition("=")[0]: str(item).partition("=")[2] for item in body["labels"]}
    if isinstance(body.get("volumes"), list):
        body["volumes"] = [_mount(item) for item in body["volumes"]]
    return body


def _mount(item):
    if not isinstance(item, str):
        return item
    source, _, rest = item.partition(":")
    target, _, mode = rest.partition(":")
    return {"type": "bind" if source[:1] in "./" else "volume", "source": source, "target": target,
            **({"read_only": True} if mode == "ro" else {})}


def _merge(base, other):
    if isinstance(base, dict) and isinstance(other, dict):
        return {**base, **{key: _merge(base[key], value) if key in base else value for key, value in other.items()}}
    if isinstance(base, list) and isinstance(other, list):
        return base + [item for item in other if item not in base]
    return other


def resolve(paths, environ=None, stdin=""):
    environ = dict(environ or {})
    model = {}
    for path in paths:
        text = stdin if path == "-" else Path(path).read_text(encoding="utf-8")
        document = _resolve(yaml.load(text, Loader=_Loader) or {}, environ)
        document["services"] = {
            name: _service(body, environ) for name, body in (document.get("services") or {}).items()}
        model = _merge(model, document)
    for body in model.get("services", {}).values():
        # Compose resolves a hook with its service's environment.
        for hook in body.get("pre_start") or []:
            hook["environment"] = {**(body.get("environment") or {}), **(hook.get("environment") or {})}
    return model


def docker(args, *, env=None, input="", **_ignored):
    """A ``command_runner``: answers ``docker compose … config``, and refuses anything else."""
    if "config" not in args:
        return SimpleNamespace(returncode=1, stdout="", stderr="not in this test")
    paths = [args[index + 1] for index, word in enumerate(args) if word == "-f"]
    try:
        return SimpleNamespace(returncode=0, stdout=json.dumps(resolve(paths, env, input)), stderr="")
    except yaml.YAMLError as exc:
        return SimpleNamespace(returncode=15, stdout="", stderr=str(exc))


def docker_ok(args, **kwargs):
    """As ``docker``, and every other command succeeds and says nothing."""
    return docker(args, **kwargs) if "config" in args else SimpleNamespace(returncode=0, stdout="", stderr="")
