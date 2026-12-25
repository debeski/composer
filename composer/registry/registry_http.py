"""One GET against a registry: the login its challenge asks for, no redirects except to blob storage, and the reason a read came back empty."""

import base64
import json
import re
import ssl
import urllib.error
import urllib.parse
import urllib.request
from typing import Any, Callable, Dict, Optional, Tuple


class RejectRedirects(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, request, fp, code, msg, headers, newurl):
        return None


_OPENER = urllib.request.build_opener(RejectRedirects)


def _open(url: str, headers: dict, *, method: str = "GET", timeout: float = 15):
    request = urllib.request.Request(url, headers=headers, method=method)
    return _OPENER.open(request, timeout=timeout)


#: Why a lookup came back empty. ``check`` and the availability document name it;
#: an empty lookup is still "unknown", never a false positive.
LOGIN_REQUIRED = "login-required"
LOGIN_REFUSED = "login-refused"
NOT_FOUND = "not-found"
UNREACHABLE = "unreachable"
CERTIFICATE = "certificate"
FAILED = "failed"

#: How ``agent check`` names each reason.
REASON_TEXT = {
    LOGIN_REQUIRED: "the registry needs a login (COMPOSER_REGISTRY_USERNAME, COMPOSER_REGISTRY_PASSWORD)",
    LOGIN_REFUSED: "the registry refused the login",
    NOT_FOUND: "the registry has no such tag",
    UNREACHABLE: "the registry is unreachable",
    CERTIFICATE: "the registry's certificate is not trusted",
    FAILED: "the registry's answer could not be read",
}

#: A registry login: (username, password or deploy token).
Credentials = Tuple[str, str]


def _basic(credentials: Credentials) -> str:
    user, password = credentials
    return "Basic " + base64.b64encode(f"{user}:{password}".encode("utf-8")).decode("ascii")


def _challenge(header: str) -> Tuple[str, Dict[str, str]]:
    scheme, _, rest = (header or "").strip().partition(" ")
    return scheme.lower(), dict(re.findall(r'(\w+)="([^"]*)"', rest))


def _unreachable(exc: OSError) -> str:
    """A certificate this client does not trust, or no answer at all."""
    cause = getattr(exc, "reason", exc)
    return CERTIFICATE if isinstance(cause, ssl.SSLCertVerificationError) else UNREACHABLE


def _refusal(code: int, authenticated: bool) -> str:
    if code in (401, 403):
        return LOGIN_REFUSED if authenticated else LOGIN_REQUIRED
    if code == 404:
        return NOT_FOUND
    return FAILED


def _token(params: Dict[str, str], timeout: float, credentials: Optional[Credentials]) -> Tuple[Optional[str], str]:
    """A pull token from the realm the registry's Bearer challenge names.

    The login goes to that realm only, over https, as Basic auth: the token
    flow of the distribution spec, which GitLab, Docker Hub and GHCR follow.
    ``_open`` refuses redirects, so the realm cannot pass it on.
    """
    realm = params.get("realm")
    if not realm:
        return None, FAILED
    parsed_realm = urllib.parse.urlsplit(realm)
    if parsed_realm.scheme != "https" or not parsed_realm.netloc:
        return None, FAILED
    query = []
    for key in ("service", "scope"):
        if params.get(key):
            query.append(f"{key}={urllib.parse.quote(params[key])}")
    url = realm + (f"?{'&'.join(query)}" if query else "")
    headers = {"Accept": "application/json"}
    if credentials:
        headers["Authorization"] = _basic(credentials)
    try:
        with _open(url, headers, timeout=timeout) as response:
            data = json.loads(response.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:  # type: ignore[attr-defined]
        return None, _refusal(exc.code, bool(credentials))
    except OSError as exc:
        return None, _unreachable(exc)
    except Exception:
        return None, FAILED
    token = (data.get("token") or data.get("access_token")) if isinstance(data, dict) else None
    if not token:
        return None, LOGIN_REFUSED if credentials else LOGIN_REQUIRED
    return token, ""


def _bearer_token(challenge: str, timeout: float, credentials: Optional[Credentials] = None) -> Optional[str]:
    scheme, params = _challenge(challenge)
    if scheme != "bearer":
        return None
    return _token(params, timeout, credentials)[0]


def _authorization(exc, timeout: float, credentials: Optional[Credentials]) -> Tuple[Optional[str], str]:
    """The Authorization header that answers a 401, or ``(None, reason)``."""
    scheme, params = _challenge(exc.headers.get("Www-Authenticate", ""))
    if scheme == "bearer":
        token, reason = _token(params, timeout, credentials)
        return (f"Bearer {token}", "") if token else (None, reason)
    if scheme == "basic" and credentials:
        return _basic(credentials), ""
    return None, LOGIN_REQUIRED


#: Redirect codes a registry answers a blob GET with.
_REDIRECTS = (301, 302, 303, 307, 308)


def _follow_to_storage(exc, accept: str, timeout: float, hops: int = 3) -> Optional[bytes]:
    """Read the storage URL a registry redirects a blob GET to, or None.

    Docker Hub (and GHCR, and ECR) do not serve blobs themselves: they answer
    with a 307 to a pre-signed CDN URL, so the image config — where the version
    label lives — is unreadable unless that one hop is followed. It is followed
    only to https, and never with the registry's Authorization header attached:
    the pre-signed URL carries its own credentials, and handing a registry the
    ability to forward ours to a host of its choosing is exactly what
    ``RejectRedirects`` exists to prevent. It still does.
    """
    while hops > 0:
        if exc.code not in _REDIRECTS:
            return None
        location = exc.headers.get("Location") or ""
        if not location.lower().startswith("https://"):
            return None
        hops -= 1
        try:
            with _open(location, {"Accept": accept}, timeout=timeout) as response:
                return response.read()
        except urllib.error.HTTPError as nested:  # type: ignore[attr-defined]
            exc = nested
        except Exception:
            return None
    return None


def _body(response) -> bytes:
    return response.read()


def _get(
    url: str,
    accept: str,
    token: Optional[str],
    timeout: float,
    *,
    credentials: Optional[Credentials] = None,
    follow: bool = False,
    read: Callable[[Any], Any] = _body,
) -> Tuple[Optional[Any], str]:
    """GET ``url`` and ``read`` the response: ``(value, "")`` or ``(None, reason)``. Never raises.

    A 401 is answered once, through the challenge (``_authorization``), unless a
    static ``token`` was already sent. ``follow`` permits the storage redirect a
    blob read needs; a manifest read leaves it off, because there the redirect is
    not part of the protocol.
    """
    headers = {"Accept": accept}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    authenticated = bool(token)
    for attempt in (1, 2):
        try:
            with _open(url, headers, timeout=timeout) as response:
                value = read(response)
            return (value, "") if value is not None else (None, FAILED)
        except urllib.error.HTTPError as exc:  # type: ignore[attr-defined]
            if exc.code in _REDIRECTS:
                body = _follow_to_storage(exc, accept, timeout) if follow else None
                return (body, "") if body is not None else (None, FAILED)
            if exc.code != 401 or authenticated or attempt == 2:
                return None, _refusal(exc.code, authenticated)
            authorization, reason = _authorization(exc, timeout, credentials)
            if not authorization:
                return None, reason
            headers["Authorization"] = authorization
            authenticated = bool(credentials)
        except OSError as exc:
            return None, _unreachable(exc)
        except Exception:
            return None, FAILED
    return None, FAILED


def _fetch_bytes(
    url: str,
    accept: str,
    token: Optional[str],
    timeout: float,
    *,
    follow: bool = False,
    credentials: Optional[Credentials] = None,
) -> Optional[bytes]:
    """GET ``url`` and return the response body, or None. Never raises."""
    return _get(url, accept, token, timeout, credentials=credentials, follow=follow)[0]
