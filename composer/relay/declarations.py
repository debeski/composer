"""The shape of one relay operation and the strict validation of a declaration: every host, parameter, header, field and limit it may name."""

from __future__ import annotations

import hashlib
import ipaddress
import json
import re
from dataclasses import dataclass, field
from typing import Any, Dict, Optional, Tuple

SCHEMA_VERSION = 1
MAX_RESPONSE_BYTES = 1024 * 1024

NAME_RE = re.compile(r"^[a-z][a-z0-9_]{0,31}(\.[a-z][a-z0-9_]{0,31}){1,3}$")
PARAM_RE = re.compile(r"^[a-z][a-z0-9_]{0,31}$")
HOST_RE = re.compile(r"^(?=.{4,253}$)([a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z]{2,63}$")
PATH_RE = re.compile(r"^/[A-Za-z0-9._~!$&'()*+,;=:@%/{}-]*$")
HEADER_NAME_RE = re.compile(r"^[A-Za-z][A-Za-z0-9-]{0,63}$")
QUERY_NAME_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]{0,31}$")
FIELD_PATH_RE = re.compile(r"^([A-Za-z0-9_]+|\[\])(\.([A-Za-z0-9_]+|\[\]))*$")
SAFE_HEADERS = {"user-agent", "accept", "accept-language"}
FORBIDDEN_AUTH_HEADERS = {
    "host", "content-length", "content-type", "transfer-encoding", "connection",
    "user-agent", "accept", "accept-language", "accept-encoding", "cookie", "upgrade",
}
DEFAULT_CONTENT_TYPES = {
    "json": ["application/json"],
    "text": ["text/html", "text/plain", "text/xml", "application/xml", "application/xhtml+xml"],
}

OPERATION_KEYS = {"name", "method", "url", "params", "headers", "auth", "response", "timeout", "rate"}
PARAM_KEYS = {"type", "in", "required", "max", "min", "pattern"}
RESPONSE_KEYS = {"type", "fields", "max_bytes", "content_types", "field_max"}
#: The longest string a JSON projection returns unless the operation says otherwise.
DEFAULT_FIELD_MAX = 2000
METHODS = {"GET", "POST"}


class OperationError(ValueError):
    """A declaration is not acceptable; the message says which rule it broke."""


@dataclass(frozen=True)
class Param:
    name: str
    kind: str
    where: str
    required: bool
    maximum: Optional[float]
    minimum: Optional[float]
    pattern: Optional[re.Pattern]


@dataclass(frozen=True)
class Operation:
    name: str
    host: str
    path: str
    params: Dict[str, Param]
    headers: Dict[str, str]
    auth: Optional[Dict[str, str]]
    response_type: str
    fields: Tuple[str, ...]
    max_bytes: int
    content_types: Tuple[str, ...]
    timeout: float
    per_minute: int
    digest: str
    builtin: bool = False
    method: str = "GET"
    field_max: int = DEFAULT_FIELD_MAX
    raw: Dict[str, Any] = field(default_factory=dict, compare=False, repr=False)

    def describe(self) -> Dict[str, Any]:
        return {
            "host": self.host,
            "method": self.method,
            "response": self.response_type,
            "auth": bool(self.auth),
            "params": sorted(self.params),
            "max_bytes": self.max_bytes,
            "per_minute": self.per_minute,
            "builtin": self.builtin,
        }


def operation_digest(raw: Dict[str, Any]) -> str:
    canonical = json.dumps(raw, sort_keys=True, separators=(",", ":"), ensure_ascii=True)
    return "sha256:" + hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _require(condition: bool, message: str) -> None:
    if not condition:
        raise OperationError(message)


def _int_in(value: Any, low: int, high: int, default: int, label: str) -> int:
    if value is None:
        return default
    _require(isinstance(value, int) and not isinstance(value, bool) and low <= value <= high,
             f"{label} must be an integer from {low} to {high}")
    return value


def parse_operation(raw: Any, *, builtin: bool = False) -> Operation:
    """Validate one declaration strictly and return it, or raise ``OperationError``."""
    _require(isinstance(raw, dict), "an operation must be an object")
    unknown = sorted(set(raw) - OPERATION_KEYS)
    _require(not unknown, f"unknown key(s): {', '.join(unknown)}")
    name = raw.get("name")
    _require(isinstance(name, str) and NAME_RE.match(name),
             "name must be namespaced like 'app.operation' (lowercase letters, digits, underscore)")
    method = raw.get("method", "GET")
    _require(method in METHODS, "method must be GET or POST")

    url = raw.get("url")
    _require(isinstance(url, str) and url.startswith("https://"), "url must start with https://")
    rest = url[len("https://"):]
    host_part, slash, tail = rest.partition("/")
    path = "/" + tail if slash else ""
    _require(path != "" and PATH_RE.match(path), "url needs a plain path and no query string or fragment")
    _require("?" not in url and "#" not in url and "@" not in host_part, "url must not carry a query, fragment or credentials")
    host = host_part[:-4] if host_part.endswith(":443") else host_part
    _require(":" not in host, "only port 443 is allowed")
    _require(bool(HOST_RE.match(host)) and host == host.lower(), "host must be a lowercase DNS name")
    try:
        ipaddress.ip_address(host)
    except ValueError:
        pass
    else:
        raise OperationError("host must be a DNS name, not an IP address")

    params: Dict[str, Param] = {}
    declared = raw.get("params", {})
    _require(isinstance(declared, dict) and len(declared) <= 16, "params must be an object of at most 16 entries")
    for pname, spec in declared.items():
        _require(isinstance(pname, str) and PARAM_RE.match(pname), f"parameter name {pname!r} is not allowed")
        _require(isinstance(spec, dict), f"parameter {pname} must be an object")
        extra = sorted(set(spec) - PARAM_KEYS)
        _require(not extra, f"parameter {pname}: unknown key(s): {', '.join(extra)}")
        kind = spec.get("type")
        _require(kind in {"string", "integer", "number"}, f"parameter {pname}: type must be string, integer or number")
        where = spec.get("in", "form" if method == "POST" else "query")
        _require(where in {"query", "path", "form"}, f"parameter {pname}: 'in' must be query, path or form")
        _require(where != "form" or method == "POST", f"parameter {pname}: form parameters need method POST")
        pattern = None
        if spec.get("pattern") is not None:
            _require(kind == "string" and isinstance(spec["pattern"], str) and len(spec["pattern"]) <= 200,
                     f"parameter {pname}: pattern applies to strings and is at most 200 characters")
            try:
                pattern = re.compile(spec["pattern"])
            except re.error as exc:
                raise OperationError(f"parameter {pname}: bad pattern ({exc})") from None
        if kind == "string":
            maximum = _int_in(spec.get("max"), 1, 256, 128, f"parameter {pname}: max")
            minimum = None
        else:
            maximum = spec.get("max")
            minimum = spec.get("min")
            for label, bound in (("max", maximum), ("min", minimum)):
                _require(bound is None or (isinstance(bound, (int, float)) and not isinstance(bound, bool)),
                         f"parameter {pname}: {label} must be a number")
        required = spec.get("required", True)
        _require(isinstance(required, bool), f"parameter {pname}: required must be true or false")
        params[pname] = Param(pname, kind, where, required, maximum, minimum, pattern)

    placeholders = set(re.findall(r"\{([a-z][a-z0-9_]*)\}", path))
    path_params = {n for n, p in params.items() if p.where == "path"}
    _require(placeholders == path_params, "path placeholders and parameters declared 'in': 'path' must match exactly")
    _require(re.sub(r"\{[a-z][a-z0-9_]*\}", "", path).count("{") == 0
             and re.sub(r"\{[a-z][a-z0-9_]*\}", "", path).count("}") == 0, "malformed path placeholder")
    for pname in path_params:
        _require(params[pname].kind == "string" and params[pname].pattern is not None,
                 f"path parameter {pname} must be a string with a pattern")

    headers: Dict[str, str] = {}
    raw_headers = raw.get("headers", {})
    _require(isinstance(raw_headers, dict) and len(raw_headers) <= 4, "headers must be an object of at most 4 entries")
    for hname, hvalue in raw_headers.items():
        _require(isinstance(hname, str) and hname.lower() in SAFE_HEADERS,
                 f"header {hname!r} is not allowed (allowed: User-Agent, Accept, Accept-Language)")
        _require(isinstance(hvalue, str) and 0 < len(hvalue) <= 200 and all(32 <= ord(c) < 127 for c in hvalue),
                 f"header {hname}: value must be printable ASCII, at most 200 characters")
        headers[hname] = hvalue

    auth = raw.get("auth")
    if auth is not None:
        _require(isinstance(auth, dict) and set(auth) <= {"placement", "name"}, "auth takes 'placement' and 'name'")
        placement = auth.get("placement")
        _require(placement in {"bearer", "header", "query", "form"}, "auth placement must be bearer, header, query or form")
        _require(placement != "form" or method == "POST", "form auth needs method POST")
        if placement == "bearer":
            _require("name" not in auth, "bearer auth takes no name")
        elif placement == "header":
            _require(isinstance(auth.get("name"), str) and HEADER_NAME_RE.match(auth["name"])
                     and auth["name"].lower() not in FORBIDDEN_AUTH_HEADERS, "auth header name is not allowed")
        else:
            _require(isinstance(auth.get("name"), str) and QUERY_NAME_RE.match(auth["name"])
                     and auth["name"] not in params, f"auth {placement} name is not allowed or collides with a parameter")

    response = raw.get("response")
    _require(isinstance(response, dict), "response is required")
    extra = sorted(set(response) - RESPONSE_KEYS)
    _require(not extra, f"response: unknown key(s): {', '.join(extra)}")
    rtype = response.get("type")
    _require(rtype in {"text", "json"}, "response type must be text or json")
    fields: Tuple[str, ...] = ()
    if rtype == "json":
        listed = response.get("fields")
        _require(isinstance(listed, list) and 1 <= len(listed) <= 32
                 and all(isinstance(f, str) and len(f) <= 120 and FIELD_PATH_RE.match(f) for f in listed),
                 "a json response needs 1 to 32 field paths such as 'main.temp' or '[].name'")
        fields = tuple(listed)
    else:
        _require("fields" not in response and "field_max" not in response, "a text response takes no fields")
    field_max = _int_in(response.get("field_max"), 1, 16384, DEFAULT_FIELD_MAX, "response field_max")
    max_bytes = _int_in(response.get("max_bytes"), 1, MAX_RESPONSE_BYTES, 262144, "response max_bytes")
    types = response.get("content_types", DEFAULT_CONTENT_TYPES[rtype])
    _require(isinstance(types, list) and 1 <= len(types) <= 8
             and all(isinstance(t, str) and re.match(r"^[a-z]+/[a-z0-9.+-]+$", t) for t in types),
             "content_types must list media types such as 'application/json'")

    timeout = raw.get("timeout", 10)
    _require(isinstance(timeout, (int, float)) and not isinstance(timeout, bool) and 1 <= timeout <= 15,
             "timeout must be 1 to 15 seconds")
    rate = raw.get("rate", {})
    _require(isinstance(rate, dict) and set(rate) <= {"per_minute"}, "rate takes 'per_minute'")
    per_minute = _int_in(rate.get("per_minute"), 1, 120, 30, "rate per_minute")

    return Operation(
        name=name, host=host, path=path, params=params, headers=headers, auth=auth,
        response_type=rtype, fields=fields, max_bytes=max_bytes, content_types=tuple(types),
        method=method, field_max=field_max,
        timeout=float(timeout), per_minute=per_minute, digest=operation_digest(raw),
        builtin=builtin, raw=raw,
    )
