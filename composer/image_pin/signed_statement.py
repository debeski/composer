"""A release's signed digest statement: download it from GitHub, verify it with Sigstore against the release workflow's identity, and read the digest it names."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Callable

from .. import versions
from .pin_lock import DIGEST_RE, Pin, PinError, REPOSITORY

GITHUB_REPOSITORY = "debeski/composer"
STATEMENT_NAME = "composer-image.json"
BUNDLE_NAME = "composer-image.json.sigstore.json"
WORKFLOW_PATH = ".github/workflows/release.yml"
OIDC_ISSUER = "https://token.actions.githubusercontent.com"
STATEMENT_SCHEMA = 1

#: Where a GitHub release download may redirect to: the release-asset CDN.
ASSET_HOSTS = {
    "github.com",
    "objects.githubusercontent.com",
    "release-assets.githubusercontent.com",
}
MAX_STATEMENT_BYTES = 16 * 1024
MAX_BUNDLE_BYTES = 256 * 1024
FETCH_TIMEOUT = 20
VERIFY_TIMEOUT = 120


def signer_identity(version: str) -> str:
    return f"https://github.com/{GITHUB_REPOSITORY}/{WORKFLOW_PATH}@refs/tags/v{version}"


def asset_url(version: str, name: str) -> str:
    return f"https://github.com/{GITHUB_REPOSITORY}/releases/download/v{version}/{name}"


# --- fetching -----------------------------------------------------------------


class _AssetRedirects(urllib.request.HTTPRedirectHandler):
    """Follow a release download only to GitHub's own asset hosts, over https."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        parsed = urllib.parse.urlparse(newurl)
        if parsed.scheme != "https" or parsed.hostname not in ASSET_HOSTS:
            raise urllib.error.HTTPError(newurl, code, "redirect to an unexpected host", headers, fp)
        return super().redirect_request(req, fp, code, msg, headers, newurl)


_OPENER = urllib.request.build_opener(_AssetRedirects)


def fetch_asset(url: str, limit: int, *, opener=None, timeout: float = FETCH_TIMEOUT) -> bytes:
    """Download one release asset, bounded. Any failure is ``unavailable``."""
    opener = opener or _OPENER
    request = urllib.request.Request(url, headers={"User-Agent": "composer-image-pin"})
    try:
        with opener.open(request, timeout=timeout) as response:
            body = response.read(limit + 1)
    except urllib.error.HTTPError as exc:
        if exc.code == 404:
            raise PinError(f"{url} does not exist (release not published, or published unsigned).",
                           unavailable=True) from exc
        raise PinError(f"GitHub answered {exc.code} for {url}.", unavailable=True) from exc
    except (OSError, ValueError) as exc:
        raise PinError(f"GitHub could not be reached for {url}: {exc}", unavailable=True) from exc
    if len(body) > limit:
        raise PinError(f"{url} is larger than {limit} bytes; refusing it.")
    return body


# --- verifying ----------------------------------------------------------------


def _sigstore_available() -> bool:
    import importlib.util

    return importlib.util.find_spec("sigstore") is not None


def verify_bundle(statement_path: str, bundle_path: str, version: str, *, runner=subprocess.run,
                  available: Callable[[], bool] = _sigstore_available) -> None:
    """Refuse unless the bundle is release.yml's signature on that tag over the statement.

    Online first, so Sigstore key rotations reach us. Then ``--offline`` against
    the trust root that ships with sigstore, so a Sigstore outage alone does not
    block updates. The bundle carries its own transparency-log proof either way.
    """
    if not available():
        raise PinError("Sigstore verification is unavailable in this Composer image.", unavailable=True)
    base = [
        sys.executable, "-m", "sigstore", "verify", "identity",
        "--bundle", bundle_path,
        "--cert-identity", signer_identity(version),
        "--cert-oidc-issuer", OIDC_ISSUER,
    ]
    details = []
    for extra in ([], ["--offline"]):
        try:
            proc = runner(base + extra + [statement_path], capture_output=True, text=True,
                          timeout=VERIFY_TIMEOUT, check=False)
        except (OSError, subprocess.SubprocessError) as exc:
            details.append(str(exc))
            continue
        if proc.returncode == 0:
            return
        lines = (proc.stderr or proc.stdout or "").strip().splitlines()
        details.append(lines[-1] if lines else f"exit {proc.returncode}")
    flat = "; ".join(detail for detail in details if detail)
    raise PinError(
        f"The signature on Composer {version}'s digest statement does not verify against "
        f"{signer_identity(version)}" + (f" ({flat[:300]})" if flat else "") + "."
    )


def check_statement(raw: bytes, version: str) -> str:
    """The digest a verified statement names, after checking it describes ``version``."""
    try:
        document = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError) as exc:
        raise PinError(f"Composer {version}'s digest statement is not JSON.") from exc
    if not isinstance(document, dict) or document.get("schema") != STATEMENT_SCHEMA:
        raise PinError(f"Composer {version}'s digest statement has an unknown schema.")
    expected = {"image": REPOSITORY, "version": version, "tag": f"v{version}"}
    for key, value in expected.items():
        if document.get(key) != value:
            raise PinError(
                f"Composer {version}'s digest statement names {key} {document.get(key)!r}, not {value!r}."
            )
    if bool(document.get("prerelease")) != versions.is_prerelease(version):
        raise PinError(f"Composer {version}'s digest statement disagrees about being a prerelease.")
    digest = str(document.get("digest") or "")
    if not DIGEST_RE.match(digest):
        raise PinError(f"Composer {version}'s digest statement carries no sha256 digest.")
    return digest


def verified_pin(version: str, *, fetch=fetch_asset, runner=subprocess.run,
                 available: Callable[[], bool] = _sigstore_available) -> Pin:
    """Download, verify and read ``version``'s signed statement."""
    statement = fetch(asset_url(version, STATEMENT_NAME), MAX_STATEMENT_BYTES)
    bundle = fetch(asset_url(version, BUNDLE_NAME), MAX_BUNDLE_BYTES)
    with tempfile.TemporaryDirectory(prefix="composer-pin-") as holder:
        statement_path = os.path.join(holder, STATEMENT_NAME)
        bundle_path = os.path.join(holder, BUNDLE_NAME)
        Path(statement_path).write_bytes(statement)
        Path(bundle_path).write_bytes(bundle)
        verify_bundle(statement_path, bundle_path, version, runner=runner, available=available)
    return Pin(version=version, digest=check_statement(statement, version))
