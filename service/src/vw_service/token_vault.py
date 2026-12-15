"""Provider access tokens at rest.

A provider gives the relayer a bearer token at registration, and the relayer must present that very
token on every request, so a hash of it is not enough: the plaintext has to be recoverable. It is
therefore stored encrypted, with AES-256-GCM under a key that is configuration and never in the
database. A copy of the database alone (a backup, a read replica, a leaked dump) then yields no token.
The provider's address is bound in as associated data, so a ciphertext moved to another provider's
row does not decrypt.
"""

from __future__ import annotations

import base64
import binascii
import secrets

PREFIX = "enc1:"


class TokenKeyError(Exception):
    """The key is missing, malformed, or not the one a stored token was encrypted with."""


class TokenCipher:
    def __init__(self, key: bytes) -> None:
        if len(key) != 32:
            raise TokenKeyError("the token key must be 32 bytes")
        self._key = key

    def __repr__(self) -> str:
        return "TokenCipher(<key>)"

    @classmethod
    def from_text(cls, text: str) -> TokenCipher:
        """A key as 64 hex digits (with or without 0x) or as base64 of 32 bytes."""
        text = text.strip()
        raw = text.removeprefix("0x")
        try:
            key = bytes.fromhex(raw) if len(raw) == 64 else base64.b64decode(text, validate=True)
        except (ValueError, binascii.Error):
            raise TokenKeyError("the token key must be 64 hex digits or base64 of 32 bytes") from None
        return cls(key)

    def seal(self, token: str, context: str) -> str:
        from Crypto.Cipher import AES

        nonce = secrets.token_bytes(12)
        cipher = AES.new(self._key, AES.MODE_GCM, nonce=nonce)
        cipher.update(context.lower().encode())
        sealed, tag = cipher.encrypt_and_digest(token.encode())
        return PREFIX + base64.b64encode(nonce + tag + sealed).decode()

    def open(self, stored: str, context: str) -> str:
        from Crypto.Cipher import AES

        try:
            raw = base64.b64decode(stored[len(PREFIX) :], validate=True)
            cipher = AES.new(self._key, AES.MODE_GCM, nonce=raw[:12])
            cipher.update(context.lower().encode())
            return cipher.decrypt_and_verify(raw[28:], raw[12:28]).decode()
        except (ValueError, binascii.Error):
            raise TokenKeyError("a stored provider token does not decrypt with the configured token key") from None


def is_sealed(stored: str) -> bool:
    return stored.startswith(PREFIX)
