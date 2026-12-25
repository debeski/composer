"""Share the SMTP relay's non-secret provider settings with ``web`` and ``worker``.

DjangoLux's System Settings Email step shows the relay's host, port, encryption
and user, and whether a password is set, read from web's own environment. The
generated compose passes them in the shared ``x-environment`` block, which
``web``, ``worker`` and ``smtp-relay`` merge::

  SMTP_RELAY_HOST: "${SMTP_RELAY_HOST:-smtp.gmail.com}"
  ...
  SMTP_RELAY_PASSWORD_SET: "${SMTP_RELAY_PASSWORD:+yes}"
  SMTP_RELAY_TLS_VERIFY: "${SMTP_RELAY_TLS_VERIFY:-True}"
  SMTP_RELAY_CA_FILE: "${SMTP_RELAY_CA_FILE:-}"

The password itself stays in ``smtp-relay``'s environment; web gets
``SMTP_RELAY_PASSWORD_SET`` (``yes`` or empty) instead. The relay reads its
certificate check (``SMTP_RELAY_TLS_VERIFY``, ``SMTP_RELAY_CA_FILE``) from its own
environment, so a compose that does not pass them leaves both out of reach.

``inspect`` reports ``current``, ``legacy`` (``pending`` names what is missing:
``mail`` when ``smtp-relay`` alone receives the settings in the generated
``"${SMTP_RELAY_<KEY>:-<default>}"`` form, ``tls`` when the certificate settings
are not passed), ``custom`` or ``no-service``. ``migrate`` moves a legacy stack's lines into the
shared block with the defaults the stack already used, validates the result with
``docker compose config`` (web sees what the relay uses, and no service but
``smtp-relay`` receives the password), archives the original under
``.xclude/composer-check/relay-env/`` and recreates the running ``web``,
``worker`` and ``smtp-relay``. Nothing here reads the secrets file, and the
password's value never appears in a preview, a message or an archive.
"""

from .compose_blocks import _relay_block, SERVICE
from .repair import _mask_password, inspect, migrate, preview
from .shared_settings import (
    CERTIFICATE_CHECK, classify, CURRENT, CUSTOM, LEGACY, MAIL, migrate_compose, NO_SERVICE, PASSWORD_SET,
    RelayEnvError, SHARED_KEYS, TLS, TLS_KEYS,
)

__all__ = [
    "_mask_password", "_relay_block", "CERTIFICATE_CHECK", "classify", "CURRENT", "CUSTOM", "inspect", "LEGACY", "MAIL",
    "migrate", "migrate_compose", "NO_SERVICE", "PASSWORD_SET", "preview", "RelayEnvError", "SERVICE", "SHARED_KEYS",
    "TLS", "TLS_KEYS",
]
