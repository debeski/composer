"""Pin Composer's own image to a digest that its release job signed.

`debeski/composer:latest` and `:beta` are moving tags, so whoever can push to
Docker Hub decides what the deployer and the resident pair run next. This module
moves that decision to the release job instead:

- Each release publishes ``composer-image.json`` on its GitHub Release: the
  version, its tag and the multi-arch index digest it pushed. Next to it is a
  Sigstore bundle, signed keylessly by ``release.yml`` running on that tag.
- `resolve()` reads the channel tag's version label from the registry. That
  label is only a hint. It then downloads that version's statement, verifies
  the bundle against the release workflow's identity for that exact tag, and
  returns ``debeski/composer:vX.Y.Z@sha256:…``.
- The pin lives in ``.composer-image`` beside ``.composer-channel``. The wrapper
  runs the deployer from it, and the generated block runs the resident pair
  from it. Pulling by digest makes the content itself tamper-proof.

A registry that lies can therefore only point a tag at a genuine older release.
`resolve()` refuses to move backwards unless the caller allows it.

Two kinds of failure are kept apart:

- **Unavailable**: GitHub cannot be reached, the assets are missing, or Sigstore
  is not installed. The explicit `--allow-unverified-composer` escape may then
  pin the registry's digest for that version's own tag.
- **Invalid**: the signature, identity or statement does not match. No flag
  overrides that.
"""

from .pin_lock import LOCK_FILENAME, lock_state, parse_ref, Pin, PinError, read_lock, REPOSITORY, write_lock
from .resolution import (
    allow_unverified_from_env, channel_version, predates_pinning_refusal, predates_signing, Resolution, resolve,
    update_pin,
)
from .signed_statement import (
    _AssetRedirects, BUNDLE_NAME, check_statement, fetch_asset, GITHUB_REPOSITORY, OIDC_ISSUER, signer_identity,
    STATEMENT_NAME,
)

__all__ = [
    "_AssetRedirects", "allow_unverified_from_env", "BUNDLE_NAME", "channel_version", "check_statement", "fetch_asset",
    "GITHUB_REPOSITORY", "LOCK_FILENAME", "lock_state", "OIDC_ISSUER", "parse_ref", "Pin", "PinError",
    "predates_pinning_refusal", "predates_signing", "read_lock", "REPOSITORY", "Resolution", "resolve",
    "signer_identity", "STATEMENT_NAME", "update_pin", "write_lock",
]
