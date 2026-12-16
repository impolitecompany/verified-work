"""The signer interface: a local key and a key in AWS KMS give the same signatures, addresses and signed
transactions. KMS is a fake client here (`FakeKms`); nothing calls AWS."""

from __future__ import annotations

import os
from typing import Any

import pytest
from eth_account import Account
from eth_keys import keys

from vw_client.canonical import keccak256
from vw_client.settlement import Domain, recover, valid_signature
from vw_client.signers import (
    HALF_N,
    SECP256K1_N,
    KmsSigner,
    LocalSigner,
    Signer,
    SignerError,
    address_from_spki,
    distinct_roles,
    kms_region,
    signature_from_der,
    signer_for,
)

SPKI_PREFIX = bytes.fromhex("3056301006072a8648ce3d020106052b8104000a034200")  # secp256k1 SubjectPublicKeyInfo
ARN = "arn:aws:kms:eu-west-1:111122223333:key/1234abcd-12ab-34cd-56ef-1234567890ab"


def der_int(value: int) -> bytes:
    raw = value.to_bytes(32, "big").lstrip(b"\x00") or b"\x00"
    if raw[0] & 0x80:
        raw = b"\x00" + raw
    return b"\x02" + bytes([len(raw)]) + raw


def der_signature(r: int, s: int) -> bytes:
    body = der_int(r) + der_int(s)
    return b"\x30" + bytes([len(body)]) + body


class FakeKms:
    """What boto3's KMS client does for an ECC_SECG_P256K1 signing key, with keys held in this object.
    `high_s` makes every signature come back with s in the high half, which real KMS does about half the time."""

    def __init__(self, high_s: bool | None = None) -> None:
        self.keys: dict[str, keys.PrivateKey] = {}
        self.spec: dict[str, tuple[str, str]] = {}
        self.calls: list[tuple[str, dict[str, Any]]] = []
        self.high_s = high_s

    def create(self, key_id: str, spec: str = "ECC_SECG_P256K1", usage: str = "SIGN_VERIFY") -> str:
        self.keys[key_id] = keys.PrivateKey(os.urandom(32))
        self.spec[key_id] = (spec, usage)
        return "0x" + self.keys[key_id].public_key.to_canonical_address().hex()

    def get_public_key(self, **kwargs: Any) -> dict[str, Any]:
        self.calls.append(("GetPublicKey", kwargs))
        key = self.keys[kwargs["KeyId"]]
        spec, usage = self.spec[kwargs["KeyId"]]
        return {"KeyId": kwargs["KeyId"], "PublicKey": SPKI_PREFIX + b"\x04" + key.public_key.to_bytes(), "KeySpec": spec, "KeyUsage": usage}

    def sign(self, **kwargs: Any) -> dict[str, Any]:
        self.calls.append(("Sign", kwargs))
        assert kwargs["MessageType"] == "DIGEST" and kwargs["SigningAlgorithm"] == "ECDSA_SHA_256" and len(kwargs["Message"]) == 32
        signature = self.keys[kwargs["KeyId"]].sign_msg_hash(kwargs["Message"])
        r, s = signature.r, signature.s
        want_high = self.high_s if self.high_s is not None else kwargs["Message"][0] & 1 == 1
        if want_high != (s > HALF_N):
            s = SECP256K1_N - s  # the other valid signature for the same message
        return {"Signature": der_signature(r, s), "SigningAlgorithm": "ECDSA_SHA_256"}


def test_a_kms_key_signs_like_a_local_key_with_low_s_and_the_right_v() -> None:
    for high_s in (True, False, None):
        kms = FakeKms(high_s)
        address = kms.create(ARN)
        signer: Signer = KmsSigner(ARN, kms)
        assert "0x" + signer.address.hex() == address and ARN in repr(signer)
        for _ in range(40):
            digest = os.urandom(32)
            signature = signer.sign_digest(digest)
            r, s, v = signature[:32], int.from_bytes(signature[32:64], "big"), signature[64]
            assert len(signature) == 65 and v in (27, 28) and 0 < s <= HALF_N and r != bytes(32)
            assert recover(digest, signature) == signer.address and valid_signature(signer.address, digest, signature)
    # Only the two permitted operations were used, with the digest and never a message to hash.
    assert {name for name, _ in kms.calls} == {"GetPublicKey", "Sign"}
    assert all(call["KeyId"] == ARN for _, call in kms.calls)


def test_a_kms_signature_of_an_eip712_message_is_what_the_contract_accepts() -> None:
    kms = FakeKms(high_s=True)
    kms.create(ARN)
    signer = KmsSigner(ARN, kms)
    domain = Domain(4217, bytes.fromhex("11" * 20))
    digest = domain.digest(keccak256(b"a job authorization"))
    assert valid_signature(signer.address, digest, signer.sign_digest(digest))
    # A local key over the same digest gives the same shape.
    local = LocalSigner(os.urandom(32))
    assert valid_signature(local.address, digest, local.sign_digest(digest))


def test_both_signers_sign_transactions_the_same_way_as_the_key_itself() -> None:
    from pytempo import Call, TempoTransaction

    raw_key = os.urandom(32)
    account = Account.from_key(raw_key)
    kms = FakeKms(high_s=True)
    kms.keys[ARN], kms.spec[ARN] = keys.PrivateKey(raw_key), ("ECC_SECG_P256K1", "SIGN_VERIFY")
    eip1559 = {
        "type": 2, "chainId": 42431, "nonce": 7, "to": "0x" + "22" * 20, "value": 0, "data": b"\x12\x34",
        "gas": 100_000, "maxFeePerGas": 2 * 10**9, "maxPriorityFeePerGas": 10**9,
    }  # fmt: skip
    tempo = TempoTransaction.create(
        chain_id=42431, gas_limit=160_000, max_fee_per_gas=2 * 10**9, max_priority_fee_per_gas=10**9, nonce=7,
        fee_token="0x20c0000000000000000000006a37da5c996874be", calls=(Call.create(to="0x" + "22" * 20, value=0, data=b"\x12\x34"),),
    )  # fmt: skip
    for signer in (LocalSigner(raw_key), KmsSigner(ARN, kms)):
        assert signer.address == bytes.fromhex(account.address[2:])
        assert signer.sign_transaction(eip1559) == bytes(account.sign_transaction(eip1559).raw_transaction)
        signed = signer.sign_transaction(tempo)
        assert signed == bytes(tempo.sign("0x" + raw_key.hex()).encode())
        decoded = TempoTransaction.decode(signed)
        assert str(decoded.recover_sender()).lower() == account.address.lower()


def test_kms_keys_of_the_wrong_kind_and_replies_that_do_not_verify_are_refused() -> None:
    kms = FakeKms()
    kms.create("alias/p256", spec="ECC_NIST_P256")
    kms.create("alias/encrypt", usage="ENCRYPT_DECRYPT")
    kms.create("alias/good")
    for key_id in ("alias/p256", "alias/encrypt"):
        with pytest.raises(SignerError, match="ECC_SECG_P256K1"):
            KmsSigner(key_id, kms)
    for bad in ("", "not a key id", "arn:aws:s3:::bucket", "https://example.test/key"):
        with pytest.raises(SignerError, match="key id, alias or ARN"):
            KmsSigner(bad, kms)
    signer = KmsSigner("alias/good", kms)
    # Another key answers in its place: the signature does not recover to this address.
    kms.keys["alias/good"] = keys.PrivateKey(os.urandom(32))
    with pytest.raises(SignerError, match="does not recover"):
        signer.sign_digest(os.urandom(32))
    with pytest.raises(SignerError, match="32 bytes"):
        signer.sign_digest(b"short")
    # DER that is not a signature, and a public key on another curve.
    for der in (b"", b"\x30\x00", der_signature(0, 1), der_signature(1, SECP256K1_N), der_signature(1, 1) + b"\x00"):
        with pytest.raises(SignerError):
            signature_from_der(der)
    p256 = bytes.fromhex("3059301306072a8648ce3d020106082a8648ce3d030107034200") + b"\x04" + bytes(64)
    with pytest.raises(SignerError, match="not a secp256k1 key"):
        address_from_spki(p256)
    with pytest.raises(SignerError):
        address_from_spki(SPKI_PREFIX + b"\x04" + bytes(63))


def test_a_role_gets_one_key_from_one_place_and_roles_do_not_share_keys() -> None:
    kms = FakeKms()
    kms.create(ARN)
    local_key = "0x" + os.urandom(32).hex()
    env = {"CALLER_KEY": local_key}
    assert signer_for("caller", {}, key_env="CALLER_KEY") is None
    local = signer_for("caller", env, key_env="CALLER_KEY")
    remote = signer_for("relayer", env, kms_key=ARN, kms_client=lambda: kms)
    assert isinstance(local, LocalSigner) and isinstance(remote, KmsSigner)
    assert local_key[2:] not in repr(local) and "0x" + local.address.hex() in repr(local)
    with pytest.raises(SignerError, match="both a local key"):
        signer_for("caller", env, key_env="CALLER_KEY", kms_key=ARN, kms_client=lambda: kms)
    distinct_roles({"caller": local, "relayer": remote, "provider": None})
    with pytest.raises(SignerError, match="use the same key"):
        distinct_roles({"caller": remote, "relayer": KmsSigner(ARN, kms)})
    assert kms_region(ARN) == "eu-west-1" and kms_region("alias/good") is None


def test_without_boto3_a_kms_signer_says_what_to_install(monkeypatch: pytest.MonkeyPatch) -> None:
    import builtins

    real_import = builtins.__import__

    def no_boto3(name: str, *args: Any, **kwargs: Any) -> Any:
        if name == "boto3":
            raise ModuleNotFoundError(name)
        return real_import(name, *args, **kwargs)

    monkeypatch.setattr(builtins, "__import__", no_boto3)
    with pytest.raises(SignerError, match=r"vw-client\[kms\]"):
        KmsSigner(ARN)


def test_a_provider_config_names_a_local_key_or_a_kms_key_and_never_both() -> None:
    from vw_client.provider_cli import ConfigError, provider_signer

    kms = FakeKms()
    kms.create("alias/provider")
    env = {"VW_PROVIDER_KEY": "0x" + os.urandom(32).hex()}
    assert isinstance(provider_signer({"key_env": "VW_PROVIDER_KEY"}, env), LocalSigner)
    remote = provider_signer({"kms_key": "alias/provider"}, env, kms)
    assert isinstance(remote, KmsSigner) and len(remote.address) == 20
    with pytest.raises(ConfigError, match="both key_env and kms_key"):
        provider_signer({"key_env": "VW_PROVIDER_KEY", "kms_key": "alias/provider"}, env, kms)
    with pytest.raises(ConfigError, match="key id, alias or ARN"):
        provider_signer({"kms_key": "nonsense key"}, env, kms)
