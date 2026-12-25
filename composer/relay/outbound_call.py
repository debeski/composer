"""One outbound call: parameters checked, the address vetted and pinned, verified TLS, and the response cut to the declared fields."""

from __future__ import annotations

import http.client
import ipaddress
import json
import socket
import ssl
from typing import Any, Callable, Dict, List, Optional, Tuple
from urllib.parse import quote, urlencode

from .declarations import DEFAULT_FIELD_MAX, Operation, Param


class RelayFailure(Exception):
    """A request could not be completed. ``code`` is the stable reason."""

    def __init__(self, code: str, detail: str = ""):
        super().__init__(code)
        self.code = code
        self.detail = detail


# --- the call ---------------------------------------------------------------

def public_address(host: str) -> ipaddress._BaseAddress:
    """Resolve once and refuse anything that is not a public address."""
    try:
        infos = socket.getaddrinfo(host, 443, type=socket.SOCK_STREAM)
    except OSError:
        raise RelayFailure("network", "name resolution failed") from None
    addresses = []
    for info in infos:
        address = ipaddress.ip_address(info[4][0].split("%")[0])
        if address.version == 6 and address.ipv4_mapped is not None:
            address = address.ipv4_mapped
        addresses.append(address)
    if not addresses:
        raise RelayFailure("network", "name resolution failed")
    for address in addresses:
        if not address.is_global or address.is_multicast:
            raise RelayFailure("blocked", "the host resolves to a non-public address")
    return addresses[0]


class PinnedHTTPSConnection(http.client.HTTPSConnection):
    """Connects to the address already vetted, verifying TLS for the real host name."""

    def __init__(self, host: str, address: ipaddress._BaseAddress, timeout: float):
        super().__init__(host, 443, timeout=timeout, context=ssl.create_default_context())
        self._address = address

    def connect(self) -> None:
        sock = socket.create_connection((str(self._address), self.port), self.timeout)
        self.sock = self._context.wrap_socket(sock, server_hostname=self.host)


def _project(node: Any, tokens: List[str], field_max: int = DEFAULT_FIELD_MAX) -> Any:
    if not tokens:
        if isinstance(node, str):
            return node[:field_max]
        return node if node is None or isinstance(node, (bool, int, float)) else None
    head, rest = tokens[0], tokens[1:]
    if head == "[]":
        return [_project(item, rest, field_max) for item in node[:100]] if isinstance(node, list) else None
    if isinstance(node, dict):
        return _project(node.get(head), rest, field_max)
    if isinstance(node, list) and head.isdigit() and int(head) < len(node):
        return _project(node[int(head)], rest, field_max)
    return None


def project_fields(data: Any, fields: Tuple[str, ...], field_max: int = DEFAULT_FIELD_MAX) -> Dict[str, Any]:
    return {path: _project(data, path.split("."), field_max) for path in fields}


def check_param(param: Param, value: Any) -> str:
    """Validate one parameter value and return its text form."""
    if param.kind == "string":
        if not isinstance(value, str) or not value or len(value) > int(param.maximum or 128):
            raise RelayFailure("invalid", f"parameter {param.name} is not an acceptable string")
        if any(ord(c) < 32 or ord(c) == 127 for c in value):
            raise RelayFailure("invalid", f"parameter {param.name} has control characters")
        if param.pattern is not None and not param.pattern.fullmatch(value):
            raise RelayFailure("invalid", f"parameter {param.name} does not match its pattern")
        return value
    kind = int if param.kind == "integer" else (int, float)
    if isinstance(value, bool) or not isinstance(value, kind):
        raise RelayFailure("invalid", f"parameter {param.name} must be a {param.kind}")
    if (param.maximum is not None and value > param.maximum) or (param.minimum is not None and value < param.minimum):
        raise RelayFailure("invalid", f"parameter {param.name} is out of range")
    return repr(value) if isinstance(value, float) else str(value)


def perform(
    operation: Operation,
    params: Dict[str, Any],
    secret: Optional[str] = None,
    *,
    resolver: Callable[[str], Any] = public_address,
    connection_factory: Callable[..., Any] = PinnedHTTPSConnection,
) -> Dict[str, Any]:
    """Make the call and return the result body fields. Raises ``RelayFailure``."""
    unknown = sorted(set(params) - set(operation.params))
    if unknown:
        raise RelayFailure("invalid", f"unknown parameter(s): {', '.join(unknown)}")
    values: Dict[str, str] = {}
    for name, param in operation.params.items():
        if name not in params:
            if param.required:
                raise RelayFailure("invalid", f"parameter {name} is required")
            continue
        values[name] = check_param(param, params[name])
    if operation.auth and not secret:
        raise RelayFailure("credentials", "this operation needs a secret")
    if secret and not operation.auth:
        raise RelayFailure("invalid", "this operation takes no secret")

    path = operation.path
    for name in [n for n, p in operation.params.items() if p.where == "path"]:
        path = path.replace("{" + name + "}", quote(values[name], safe=""))
    query = [(n, v) for n, v in values.items() if operation.params[n].where == "query"]
    form = [(n, v) for n, v in values.items() if operation.params[n].where == "form"]
    headers = {"Accept-Encoding": "identity", "Connection": "close", "User-Agent": "composer-relay/1"}
    headers.update(operation.headers)
    if operation.auth:
        placement = operation.auth["placement"]
        if placement == "bearer":
            headers["Authorization"] = f"Bearer {secret}"
        elif placement == "header":
            headers[operation.auth["name"]] = str(secret)
        elif placement == "form":
            form.append((operation.auth["name"], str(secret)))
        else:
            query.append((operation.auth["name"], str(secret)))
    target = path + ("?" + urlencode(query) if query else "")
    body_out: Optional[bytes] = None
    if operation.method == "POST":
        body_out = urlencode(form).encode("ascii")
        headers["Content-Type"] = "application/x-www-form-urlencoded"
        headers["Content-Length"] = str(len(body_out))

    address = resolver(operation.host)
    connection = connection_factory(operation.host, address, operation.timeout)
    try:
        try:
            if body_out is None:
                connection.request("GET", target, headers=headers)
            else:
                connection.request("POST", target, body=body_out, headers=headers)
            response = connection.getresponse()
            status = response.status
            content_type = (response.getheader("Content-Type") or "").split(";")[0].strip().lower()
            body = response.read(operation.max_bytes + 1)
        except (OSError, http.client.HTTPException):
            raise RelayFailure("network", "the request failed") from None
    finally:
        connection.close()
    if status in (401, 403):
        raise RelayFailure("credentials", f"the server answered {status}")
    if not 200 <= status < 300:
        raise RelayFailure("provider", f"the server answered {status}")
    allowed = set(operation.content_types) | (
        {content_type} if operation.response_type == "json" and content_type.endswith("+json") else set()
    )
    if content_type not in allowed:
        raise RelayFailure("response", "the server sent an unexpected content type")
    if len(body) > operation.max_bytes:
        raise RelayFailure("response", "the response is larger than the operation allows")
    if operation.response_type == "json":
        try:
            data = project_fields(json.loads(body), operation.fields, operation.field_max)
        except ValueError:
            raise RelayFailure("response", "the response is not valid JSON") from None
        return {"http_status": status, "content_type": content_type, "bytes": len(body), "data": data}
    return {
        "http_status": status, "content_type": content_type, "bytes": len(body),
        "data": body.decode("utf-8", "replace"),
    }
