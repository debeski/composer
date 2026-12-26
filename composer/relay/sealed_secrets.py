"""The agent's private relay keys, and opening a secret DjangoLux sealed to them for one request."""

from __future__ import annotations

import base64
import hashlib
import json
import re
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict

from .. import safe_files
from .declarations import SCHEMA_VERSION

ALGORITHM = "x25519-hkdf-sha256-chacha20poly1305"
KDF_INFO = b"composer-relay-v1"
SECRET_RE = re.compile(r"^[\x21-\x7e]{1,512}$")


# --- sealed secrets ---------------------------------------------------------

def _b64(data: bytes) -> str:
    return base64.b64encode(data).decode("ascii")


def _unb64(value: Any) -> bytes:
    if not isinstance(value, str) or len(value) > 2048:
        raise ValueError("not base64")
    return base64.b64decode(value.encode("ascii"), validate=True)


def _key_id(public_raw: bytes) -> str:
    return hashlib.sha256(public_raw).hexdigest()[:16]


class KeyStore:
    """The agent's private relay keys. Lives in the agent-only state volume."""

    def __init__(self, path: Path):
        self.path = Path(path)
        self._keys: Dict[str, bytes] = {}
        self.current_id = ""
        self._load()

    def _load(self) -> None:
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
            for item in data.get("keys", []):
                self._keys[str(item["key_id"])] = _unb64(item["private"])
            self.current_id = str(data.get("current") or "")
        except (OSError, ValueError, KeyError, TypeError):
            self._keys, self.current_id = {}, ""
        if self.current_id not in self._keys:
            self._generate()

    def _generate(self) -> None:
        from cryptography.hazmat.primitives import serialization
        from cryptography.hazmat.primitives.asymmetric.x25519 import X25519PrivateKey

        private = X25519PrivateKey.generate()
        raw = private.private_bytes(
            serialization.Encoding.Raw, serialization.PrivateFormat.Raw, serialization.NoEncryption(),
        )
        public = private.public_key().public_bytes(serialization.Encoding.Raw, serialization.PublicFormat.Raw)
        self.current_id = _key_id(public)
        self._keys[self.current_id] = raw
        self._save()

    def _save(self) -> None:
        payload = {
            "schema_version": SCHEMA_VERSION,
            "current": self.current_id,
            "keys": [{"key_id": k, "private": _b64(v)} for k, v in self._keys.items()],
        }
        safe_files.atomic_write_text(self.path, json.dumps(payload), mode=0o600)

    def public_document(self) -> Dict[str, Any]:
        from cryptography.hazmat.primitives import serialization
        from cryptography.hazmat.primitives.asymmetric.x25519 import X25519PrivateKey

        private = X25519PrivateKey.from_private_bytes(self._keys[self.current_id])
        public = private.public_key().public_bytes(serialization.Encoding.Raw, serialization.PublicFormat.Raw)
        return {
            "schema_version": SCHEMA_VERSION,
            "algorithm": ALGORITHM,
            "key_id": self.current_id,
            "public_key": _b64(public),
            "published_at": _now(),
        }

    def open(self, envelope: Any, operation_id: str, operation: str) -> str:
        """Decrypt a sealed secret bound to this request. Raises ``ValueError``."""
        from cryptography.exceptions import InvalidTag
        from cryptography.hazmat.primitives import hashes, serialization
        from cryptography.hazmat.primitives.asymmetric.x25519 import X25519PrivateKey, X25519PublicKey
        from cryptography.hazmat.primitives.ciphers.aead import ChaCha20Poly1305
        from cryptography.hazmat.primitives.kdf.hkdf import HKDF

        if not isinstance(envelope, dict) or set(envelope) != {"key_id", "epk", "nonce", "ct"}:
            raise ValueError("malformed sealed secret")
        raw_private = self._keys.get(str(envelope["key_id"]))
        if raw_private is None:
            raise ValueError("sealed to an unknown key")
        epk, nonce, ciphertext = _unb64(envelope["epk"]), _unb64(envelope["nonce"]), _unb64(envelope["ct"])
        if len(epk) != 32 or len(nonce) != 12 or not 16 < len(ciphertext) <= 1024:
            raise ValueError("malformed sealed secret")
        private = X25519PrivateKey.from_private_bytes(raw_private)
        public = private.public_key().public_bytes(serialization.Encoding.Raw, serialization.PublicFormat.Raw)
        shared = private.exchange(X25519PublicKey.from_public_bytes(epk))
        key = HKDF(algorithm=hashes.SHA256(), length=32, salt=epk + public, info=KDF_INFO).derive(shared)
        try:
            plain = ChaCha20Poly1305(key).decrypt(nonce, ciphertext, f"{operation_id}\0{operation}".encode())
        except InvalidTag:
            raise ValueError("sealed secret does not belong to this request") from None
        secret = plain.decode("utf-8")
        if not SECRET_RE.match(secret):
            raise ValueError("secret has unusable characters")
        return secret


# --- the spool --------------------------------------------------------------

def _now() -> str:
    return datetime.now(timezone.utc).isoformat()
