"""Encryption of stored exchange credentials."""
from __future__ import annotations

import hashlib
import json

from cryptography.fernet import Fernet, InvalidToken


class SecretsKeyError(RuntimeError):
    pass


def _fernet(key: str) -> Fernet:
    if not key:
        raise SecretsKeyError("SECRETS_KEY is not set; run scripts/init-env.sh")
    try:
        return Fernet(key.encode())
    except ValueError as e:
        raise SecretsKeyError("SECRETS_KEY is not a valid key; run scripts/init-env.sh on a fresh .env") from e


def encrypt(key: str, credentials: dict[str, str]) -> str:
    return _fernet(key).encrypt(json.dumps(credentials, sort_keys=True).encode()).decode()


def decrypt(key: str, blob: str) -> dict[str, str]:
    try:
        return json.loads(_fernet(key).decrypt(blob.encode()))
    except InvalidToken as e:
        raise SecretsKeyError("stored credentials cannot be decrypted: SECRETS_KEY has changed") from e


def fingerprint(exchange: str, account_key: str) -> str:
    """Identifies an exchange account without storing its key in the clear."""
    return hashlib.sha256(f"{exchange}:{account_key}".encode()).hexdigest()
