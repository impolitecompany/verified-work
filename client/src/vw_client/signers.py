"""Who signs: one interface, two places a secp256k1 key can live.

`Signer` is what every signing site takes: an address, `sign_digest` for 32-byte digests (the EIP-712
messages of the market: job authorizations, commits, reveals, answers, quotes, registrations, vouchers) and
`sign_transaction` for a transaction the holder of the key sends.

- `LocalSigner` holds the key in the process. For tests, local trials and testnet keystores.
- `KmsSigner` never holds the key: it lives in AWS KMS (asymmetric, key spec `ECC_SECG_P256K1`) and the
  process may only ask KMS to sign a digest (`kms:Sign` with `MessageType=DIGEST`) and to show the public key
  (`kms:GetPublicKey`). The address is derived from that public key. KMS returns a DER signature with no
  recovery id and with either `s`; this module puts `s` in the low half of the curve order, as the contract
  requires, and finds `v` by recovering with both parities and keeping the one that gives the address.

Credentials for KMS come only from the AWS default provider chain (on ECS: the task role). Nothing here
reads a credential from configuration, and configuration names keys by id or ARN only.
"""

from __future__ import annotations

import re
from abc import ABC, abstractmethod
from collections.abc import Callable, Mapping
from typing import Any

from .canonical import keccak256

SECP256K1_N = 0xFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFEBAAEDCE6AF48A03BBFD25E8CD0364141
HALF_N = SECP256K1_N // 2
KMS_KEY_SPEC = "ECC_SECG_P256K1"
OID_EC_PUBLIC_KEY = bytes.fromhex("2a8648ce3d0201")  # 1.2.840.10045.2.1
OID_SECP256K1 = bytes.fromhex("2b8104000a")  # 1.3.132.0.10
KMS_ARN = re.compile(r"^arn:(aws[a-z-]*):kms:([a-z0-9-]+):(\d{12}):(key|alias)/[A-Za-z0-9/_+=,.@:-]+$")
KMS_ID = re.compile(r"^([0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}|mrk-[0-9a-f]{32}|alias/[A-Za-z0-9/_-]+)$")


class SignerError(Exception):
    """A key cannot be used: wrong kind of key, a reply that does not verify, or a bad configuration."""


class Signer(ABC):
    """A secp256k1 key that signs 32-byte digests and transactions. No implementation shows key material."""

    address: bytes  # 20 bytes

    @abstractmethod
    def sign_digest(self, digest: bytes) -> bytes:
        """65 bytes: r || s || v, v in {27, 28}, low s."""

    def sign_transaction(self, transaction: Any) -> bytes:
        """The signed, encoded transaction. `transaction` is a `pytempo.TempoTransaction` (a Tempo transaction,
        which can name the token its fee is paid in) or a dict of EIP-1559 fields as `eth_account` takes them.
        Only the signing hash goes to the key, so this is the same for a local key and for KMS."""
        if isinstance(transaction, Mapping):
            from eth_account._utils.legacy_transactions import (
                encode_transaction,
                serializable_unsigned_transaction_from_dict,
            )

            unsigned = serializable_unsigned_transaction_from_dict(dict(transaction))
            r, s, v = _split(self.sign_digest(bytes(unsigned.hash())))
            return bytes(encode_transaction(unsigned, vrs=(v - 27, r, s)))
        import attrs
        from pytempo import as_address  # type: ignore[import-untyped]
        from pytempo.models import Signature  # type: ignore[import-untyped]

        r, s, v = _split(self.sign_digest(bytes(transaction.get_signing_hash(for_fee_payer=False))))
        signed = attrs.evolve(
            transaction, sender_signature=Signature(r=r, s=s, v=v), sender_address=as_address("0x" + self.address.hex())
        )
        return bytes(signed.encode())

    def __repr__(self) -> str:
        return f"{type(self).__name__}(0x{self.address.hex()})"


def _split(signature: bytes) -> tuple[int, int, int]:
    return int.from_bytes(signature[:32], "big"), int.from_bytes(signature[32:64], "big"), signature[64]


class LocalSigner(Signer):
    """The key is in this process. The key never appears in a repr."""

    def __init__(self, private_key: bytes | str) -> None:
        from eth_account import Account

        self._account = Account.from_key(private_key)
        self.address = bytes.fromhex(self._account.address[2:])

    def sign_digest(self, digest: bytes) -> bytes:
        signed = self._account.unsafe_sign_hash(digest)
        return bytes(signed.signature)


# ---- DER, as much of it as a public key and a signature need ----------------------------------------


def _der(data: bytes, offset: int, tag: int) -> tuple[bytes, int]:
    """(the content of the element with `tag` at `offset`, the offset after it). Definite lengths only."""
    if offset + 2 > len(data) or data[offset] != tag:
        raise SignerError("unexpected DER structure")
    length = data[offset + 1]
    start = offset + 2
    if length & 0x80:
        count = length & 0x7F
        if count == 0 or count > 2 or start + count > len(data):
            raise SignerError("unexpected DER length")
        length = int.from_bytes(data[start : start + count], "big")
        start += count
    end = start + length
    if end > len(data):
        raise SignerError("truncated DER")
    return data[start:end], end


def public_key_from_spki(spki: bytes) -> bytes:
    """The 64 bytes X || Y of a secp256k1 key from its DER SubjectPublicKeyInfo. Refuses any other curve."""
    body, end = _der(spki, 0, 0x30)
    if end != len(spki):
        raise SignerError("trailing bytes after the public key")
    algorithm, after = _der(body, 0, 0x30)
    key_type, curve_at = _der(algorithm, 0, 0x06)
    curve, _ = _der(algorithm, curve_at, 0x06)
    if key_type != OID_EC_PUBLIC_KEY or curve != OID_SECP256K1:
        raise SignerError("the key is not a secp256k1 key")
    bits, _ = _der(body, after, 0x03)
    if len(bits) != 66 or bits[0] != 0 or bits[1] != 0x04:
        raise SignerError("the public key is not an uncompressed secp256k1 point")
    return bits[2:]


def address_from_spki(spki: bytes) -> bytes:
    return keccak256(public_key_from_spki(spki))[12:]


def signature_from_der(der: bytes) -> tuple[int, int]:
    """(r, s) of an ECDSA signature in DER, each within 1..n-1."""
    body, end = _der(der, 0, 0x30)
    if end != len(der):
        raise SignerError("trailing bytes after the signature")
    r_bytes, at = _der(body, 0, 0x02)
    s_bytes, end = _der(body, at, 0x02)
    if end != len(body):
        raise SignerError("trailing bytes inside the signature")
    r, s = int.from_bytes(r_bytes, "big"), int.from_bytes(s_bytes, "big")
    if not (0 < r < SECP256K1_N and 0 < s < SECP256K1_N):
        raise SignerError("signature values out of range")
    return r, s


def kms_region(key_id: str) -> str | None:
    """The region an ARN names; None for a bare key id (the default chain's region is used)."""
    match = KMS_ARN.match(key_id)
    return match.group(2) if match else None


def check_kms_key_id(key_id: str) -> str:
    key_id = key_id.strip()
    if not (KMS_ARN.match(key_id) or KMS_ID.match(key_id)):
        raise SignerError("a KMS key is named by its key id, alias or ARN")
    return key_id


class KmsSigner(Signer):
    """A key in AWS KMS. `client` is a boto3 KMS client (tests pass a fake with `get_public_key` and `sign`);
    by default one is made with the default credential chain."""

    def __init__(self, key_id: str, client: Any | None = None) -> None:
        self.key_id = check_kms_key_id(key_id)
        if client is None:
            try:
                import boto3  # type: ignore[import-not-found,import-untyped,unused-ignore]
            except ModuleNotFoundError:
                raise SignerError('KMS signing needs boto3: install "vw-client[kms]"') from None
            # No credentials are passed: boto3 finds them itself (on ECS, the task role).
            client = boto3.client("kms", region_name=kms_region(self.key_id))
        self._client = client
        described = client.get_public_key(KeyId=self.key_id)
        if described.get("KeySpec") != KMS_KEY_SPEC or described.get("KeyUsage") != "SIGN_VERIFY":
            raise SignerError(f"the KMS key must have key spec {KMS_KEY_SPEC} and usage SIGN_VERIFY")
        self.address = address_from_spki(bytes(described["PublicKey"]))

    def __repr__(self) -> str:
        return f"KmsSigner(0x{self.address.hex()}, key={self.key_id})"

    def sign_digest(self, digest: bytes) -> bytes:
        from .settlement import recover

        if len(digest) != 32:
            raise SignerError("a digest is 32 bytes")
        reply = self._client.sign(KeyId=self.key_id, Message=digest, MessageType="DIGEST", SigningAlgorithm="ECDSA_SHA_256")
        r, s = signature_from_der(bytes(reply["Signature"]))
        if s > HALF_N:
            s = SECP256K1_N - s
        body = r.to_bytes(32, "big") + s.to_bytes(32, "big")
        for v in (27, 28):
            if recover(digest, body + bytes([v])) == self.address:
                return body + bytes([v])
        raise SignerError("KMS returned a signature that does not recover to this key's address")


# ---- which signer a role gets -----------------------------------------------------------------------


def signer_for(
    role: str,
    env: Mapping[str, str],
    *,
    key_env: str = "",
    kms_key: str = "",
    kms_client: Callable[[], Any] | None = None,
) -> Signer | None:
    """The signer of one role, or None when the role has no key. `key_env` is the NAME of an environment
    variable holding a local key; `kms_key` is a KMS key id, alias or ARN. A role has one or the other."""
    local = env.get(key_env, "").strip() if key_env else ""
    if local and kms_key:
        raise SignerError(f"the {role} role has both a local key ({key_env}) and a KMS key: configure one")
    if kms_key:
        return KmsSigner(kms_key, kms_client() if kms_client else None)
    if local:
        return LocalSigner(local)
    return None


def distinct_roles(signers: Mapping[str, Signer | None]) -> None:
    """Refuses two roles on one key: a role's key is limited to what that role does, and sharing it would
    let one role sign as the other."""
    seen: dict[bytes, str] = {}
    for role, signer in signers.items():
        if signer is None:
            continue
        if signer.address in seen:
            raise SignerError(f"the {role} role and the {seen[signer.address]} role use the same key; each role needs its own")
        seen[signer.address] = role
