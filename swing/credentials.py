"""Encrypt the read-only Kotak consumer key before saving it in private Postgres."""
from __future__ import annotations

import base64
import hashlib
import os

from cryptography.hazmat.primitives.ciphers.aead import AESGCM

_CONTEXT = b"swing-intelligence:kotak-consumer-key:v1"


def _derive_key(password: str, salt: bytes) -> bytes:
    if len(password) < 12:
        raise ValueError("portal password must be at least 12 characters to save a broker key")
    return hashlib.scrypt(password.encode(), salt=salt, n=2**14, r=8, p=1, dklen=32)


def encrypt_key(consumer_key: str, portal_password: str) -> str:
    if not consumer_key or len(consumer_key) > 4096:
        raise ValueError("invalid consumer key")
    salt, nonce = os.urandom(16), os.urandom(12)
    ciphertext = AESGCM(_derive_key(portal_password, salt)).encrypt(nonce, consumer_key.encode(), _CONTEXT)
    return base64.urlsafe_b64encode(salt + nonce + ciphertext).decode("ascii")


def decrypt_key(encoded: str, portal_password: str) -> str:
    raw = base64.urlsafe_b64decode(encoded)
    if len(raw) < 45:
        raise ValueError("invalid encrypted key")
    salt, nonce, ciphertext = raw[:16], raw[16:28], raw[28:]
    return AESGCM(_derive_key(portal_password, salt)).decrypt(nonce, ciphertext, _CONTEXT).decode()
