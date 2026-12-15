# Copyright (c) 2026 Cerid AI. All rights reserved.
# SPDX-License-Identifier: FSL-1.1-ALv2

"""Field-level Fernet encryption for sensitive metadata (opt-in via CERID_ENCRYPTION_KEY)."""

from __future__ import annotations

import hashlib
import logging
import os
import threading

import sentry_sdk

from errors import ConfigError

logger = logging.getLogger("ai-companion.encryption")

_encryptor: FieldEncryptor | None = None
_initialized = False

ENCRYPTED_PREFIX = "enc:v1:"


def is_encryption_enabled() -> bool:
    """Check if encryption is configured and available."""
    key = os.getenv("CERID_ENCRYPTION_KEY", "")
    if not key:
        return False
    try:
        # Verify cryptography is available
        from cryptography.fernet import Fernet  # noqa: F401
        return True
    except ImportError:
        logger.warning(
            "CERID_ENCRYPTION_KEY is set but 'cryptography' package is not installed. "
            "Install with: pip install cryptography"
        )
        return False


class FieldEncryptor:
    """Symmetric field encryption using Fernet (AES-128-CBC + HMAC-SHA256)."""

    def __init__(self, key: str):
        from cryptography.fernet import Fernet

        try:
            self._fernet = Fernet(key.encode() if isinstance(key, str) else key)
        except (ConfigError, ValueError, OSError, RuntimeError, AttributeError, TypeError, KeyError) as e:
            raise ValueError(
                f"Invalid encryption key: {e}. "
                f"Generate a valid key with: "
                f'python -c "from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())"'
            ) from e

        self._key_hash = hashlib.sha256(key.encode() if isinstance(key, str) else key).hexdigest()[:16]

    @property
    def key_hash(self) -> str:
        """Return truncated hash of the encryption key (for verification, NOT the key itself)."""
        return self._key_hash

    def encrypt(self, plaintext: str) -> str:
        """Encrypt a string field value, returning a prefixed ciphertext string."""
        if not plaintext:
            return plaintext

        if plaintext.startswith(ENCRYPTED_PREFIX):
            return plaintext

        token = self._fernet.encrypt(plaintext.encode("utf-8"))
        return ENCRYPTED_PREFIX + token.decode("ascii")

    def decrypt(self, ciphertext: str) -> str:
        """Decrypt a field value. Returns unencrypted values as-is (backward compatible)."""
        from cryptography.fernet import InvalidToken

        if not ciphertext:
            return ciphertext

        if not ciphertext.startswith(ENCRYPTED_PREFIX):
            return ciphertext  # Not encrypted — return as-is

        token = ciphertext[len(ENCRYPTED_PREFIX):]
        try:
            return self._fernet.decrypt(token.encode("ascii")).decode("utf-8")
        except (ConfigError, ValueError, OSError, RuntimeError, AttributeError, TypeError, KeyError, InvalidToken):
            logger.exception("encryption.decrypt_failed")
            sentry_sdk.capture_exception()
            return ciphertext  # preserved: key-rotation debugging fallback

    def encrypt_dict(self, data: dict, fields: list[str]) -> dict:
        """Encrypt specified fields in a dictionary."""
        result = dict(data)
        for field in fields:
            if field in result and isinstance(result[field], str) and result[field]:
                result[field] = self.encrypt(result[field])
        return result

    def decrypt_dict(self, data: dict, fields: list[str]) -> dict:
        """Decrypt specified fields in a dictionary."""
        result = dict(data)
        for field in fields:
            if field in result and isinstance(result[field], str) and result[field]:
                result[field] = self.decrypt(result[field])
        return result


_encryptor_lock = threading.Lock()


def get_encryptor() -> FieldEncryptor | None:
    """Get the singleton encryptor instance (None if not configured)."""
    global _encryptor, _initialized

    if _initialized:
        return _encryptor

    with _encryptor_lock:
        if _initialized:
            return _encryptor

        key = os.getenv("CERID_ENCRYPTION_KEY", "")

        if not key:
            logger.debug("Encryption disabled: CERID_ENCRYPTION_KEY not set")
            _encryptor = None
            _initialized = True
            return None

        try:
            _encryptor = FieldEncryptor(key)
            logger.info(f"Encryption enabled (key hash: {_encryptor.key_hash})")
            _initialized = True
            return _encryptor
        except (ImportError, ValueError):
            logger.exception("encryption.init_failed")
            sentry_sdk.capture_exception()
            _encryptor = None
            _initialized = True
            return None


def warn_if_key_missing() -> bool:
    """Log a startup WARNING when no encryption key is configured.

    Returns True when the warning was emitted. A malformed key is not handled
    here: ``get_encryptor`` logs ``encryption.init_failed`` and, when sync
    encryption is requested, ``config.settings`` refuses to start.
    """
    if os.getenv("CERID_ENCRYPTION_KEY", ""):
        return False
    logger.warning(
        "CERID_ENCRYPTION_KEY is not set: field encryption is OFF. Per-user API "
        "keys, user-state sync files and Chroma chunk summaries are stored in "
        "plaintext. Fix: generate a key (python src/mcp/utils/encryption_key.py "
        "generate), add CERID_ENCRYPTION_KEY=<key> to .env, restart, and confirm "
        "invariants.encryption_key on GET /health. See docs/OPERATIONS.md "
        "(Field-level encryption)."
    )
    return True


def encrypt_field(value: str) -> str:
    """Encrypt a single field if encryption is enabled, else return unchanged."""
    enc = get_encryptor()
    if enc is None:
        return value
    return enc.encrypt(value)


def decrypt_field(value: str) -> str:
    """Decrypt a single field if encryption is enabled, else return unchanged."""
    enc = get_encryptor()
    if enc is None:
        return value
    return enc.decrypt(value)


# Empty: every Neo4j field once listed here (filename, summary, keywords) is
# queried by value (STARTS/ENDS/CONTAINS, exact-match dedup, or an index) —
# Fernet ciphertext is non-deterministic, so encrypting any of them breaks
# search/dedup. Full at-rest protection for the graph store is via VOLUME
# encryption (see docs/OPERATIONS.md).
NEO4J_ENCRYPTED_FIELDS: list[str] = []
# Empty: filename/domain are parsed and grouped by audit analytics (breaks if
# ciphertext), and "extra" has no literal write path (always spread via
# **extra). Full at-rest protection for Redis is via VOLUME encryption.
REDIS_ENCRYPTED_FIELDS: list[str] = []
# "summary" only: display-only per-chunk metadata with no Chroma `where=`
# filter targeting it, so it's safe to field-encrypt. "filename" is dropped —
# it IS filtered on (metadata_filter / BM25 re-filter) and would break search.
CHROMA_ENCRYPTED_FIELDS = ["summary"]


def reset_encryptor():
    """Reset the singleton (for testing only)."""
    global _encryptor, _initialized
    _encryptor = None
    _initialized = False
