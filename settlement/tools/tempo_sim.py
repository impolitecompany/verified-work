#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-only
"""Measure WorkSettlement on Tempo's own node, read-only.

Runs one `eth_simulateV1` request against a Tempo RPC. Nothing is signed for or sent to the network:
the request deploys the contract inside the simulation, moves OUSD from an existing holder to a
throwaway caller inside the simulation (validation is off, so no key of the holder is needed), opens a
real MPP channel on the TIP20ChannelReserve precompile, and runs every measured call in sequence.
All job signatures are made locally with throwaway keys derived from fixed strings.

Usage (from settlement/, after `forge build`):
    python tools/tempo_sim.py mainnet|testnet [--out gas/tempo-<chainId>.json]
Needs: eth-account, eth-abi (for example `uv run --with eth-account --with eth-abi python tools/tempo_sim.py testnet`).
"""
import json
import sys
import urllib.request
from pathlib import Path

import rlp
from eth_abi import decode, encode
from eth_account import Account
from eth_utils import keccak, to_checksum_address

NETWORKS = {
    "mainnet": ("https://rpc.tempo.xyz", 4217),
    "testnet": ("https://rpc.moderato.tempo.xyz", 42431),
}
OUSD = "0x20c0000000000000000000006a37da5c996874be"
RESERVE = "0x4d50500000000000000000000000000000000000"
HOLDER = "0x58aa7ce42e1d13b2919e2ac7e006c4fbc171442c"  # holds OUSD on both networks; only impersonated in simulation
ROOT = Path(__file__).resolve().parent.parent

# JobAuthorization: caller, nonce, token, providerA, providerB, midProvider, trustedProvider, taskClass, specHash,
# maxPriceA, maxPriceB, maxPriceMid, maxPriceTrusted, maxFeeBps, maxFlatFee, budget, revealDeadline, expiry
AUTH_T = "(address,uint256,address,address,address,address,address,bytes32,bytes32,uint256,uint256,uint256,uint256,uint256,uint256,uint256,uint256,uint256)"
# Settlement: auth, priceA, answerHashA, saltA, commitmentA, priceB, answerHashB, saltB, commitmentB,
# priceMid, midHash, priceTrusted, trustedHash, callerSig, sigA, sigB, midSig, trustedSig
SETTLEMENT_T = f"({AUTH_T},uint256,bytes32,bytes32,bytes32,uint256,bytes32,bytes32,bytes32,uint256,bytes32,uint256,bytes32,bytes,bytes,bytes,bytes,bytes)"
# Indices into a settlement tuple.
I_COMMIT_B, I_PRICE_MID, I_MID_HASH, I_PRICE_T, I_TRUSTED_HASH, I_SIG_A, I_SIG_B, I_MID_SIG, I_TRUSTED_SIG = 8, 9, 10, 11, 12, 14, 15, 16, 17
DESC_T = "(address,address,address,address,bytes32,address,bytes32)"
PULL_T = f"({DESC_T},uint96,bytes)"

AUTH_TYPEHASH = keccak(
    text="JobAuthorization(address caller,uint256 nonce,address token,address providerA,address providerB,address midProvider,address trustedProvider,bytes32 taskClass,bytes32 specHash,uint256 maxPriceA,uint256 maxPriceB,uint256 maxPriceMid,uint256 maxPriceTrusted,uint256 maxFeeBps,uint256 maxFlatFee,uint256 budget,uint256 revealDeadline,uint256 expiry)"
)
COMMIT_TYPEHASH = keccak(text="ProviderCommit(bytes32 jobKey,address provider,uint256 price,bytes32 commitment)")
REVEAL_TYPEHASH = keccak(
    text="ProviderReveal(bytes32 jobKey,address provider,uint256 price,bytes32 answerHash,bytes32 salt,bytes32 counterpartyCommitment)"
)
MID_TYPEHASH = keccak(
    text="MidAnswer(bytes32 jobKey,uint256 price,bytes32 commitmentA,bytes32 commitmentB,bytes32 answerHash)"
)
TRUSTED_TYPEHASH = keccak(
    text="TrustedAnswer(bytes32 jobKey,uint256 price,bytes32 commitmentA,bytes32 commitmentB,bytes32 answerHash)"
)
DOMAIN_TYPEHASH = keccak(text="EIP712Domain(string name,string version,uint256 chainId,address verifyingContract)")
VOUCHER_TYPEHASH = keccak(text="Voucher(bytes32 channelId,uint96 cumulativeAmount)")

PRICE_A, PRICE_B, PRICE_M, PRICE_T, FEE_BPS = 10_000, 12_345, 30_000, 100_000, 200
MAX_FLAT_FEE, FLAT_FEE = 10_000, 2_500  # the contract's upper bound; the value the flat-fee rows set
BUDGET = 10_100 + 12_468 + 101_000 + MAX_FLAT_FEE
BUDGET_MID = BUDGET + 30_300
ZERO32 = b"\0" * 32
ZERO_ADDR = "0x" + "00" * 20


def key(name):
    return Account.from_key(keccak(text="verified-work settlement simulation key: " + name))


OWNER, RELAYER, CALLER, PA, PB, TP, MP = (
    key(n) for n in ("owner", "relayer", "caller", "providerA", "providerB", "trusted", "mid")
)


def sel(sig):
    return keccak(text=sig)[:4]


def call_data(sig, types, args):
    return "0x" + (sel(sig) + encode(types, args)).hex()


def sign(account, digest):
    return bytes(Account.unsafe_sign_hash(digest, account.key).signature)


def sign_compact(account, digest):
    s = Account.unsafe_sign_hash(digest, account.key)
    vs = s.s | ((s.v - 27) << 255)
    return s.r.to_bytes(32, "big") + vs.to_bytes(32, "big")


class Rpc:
    def __init__(self, url):
        self.url = url

    def __call__(self, method, params, timeout=60):
        req = urllib.request.Request(
            self.url,
            json.dumps({"jsonrpc": "2.0", "id": 1, "method": method, "params": params}).encode(),
            {"content-type": "application/json", "user-agent": "curl/8"},
        )
        out = json.load(urllib.request.urlopen(req, timeout=timeout))
        if "error" in out:
            raise RuntimeError(str(out["error"])[:400])
        return out["result"]


class Signer:
    """EIP-712 hashing for one WorkSettlement deployment, independent of the contract."""

    def __init__(self, chain_id, contract):
        self.domain = keccak(
            encode(
                ["bytes32", "bytes32", "bytes32", "uint256", "address"],
                [DOMAIN_TYPEHASH, keccak(text="WorkSettlement"), keccak(text="3"), chain_id, contract],
            )
        )

    def digest(self, struct_hash):
        return keccak(b"\x19\x01" + self.domain + struct_hash)

    @staticmethod
    def job_key(auth):
        return keccak(AUTH_TYPEHASH + encode([AUTH_T], [auth]))

    @staticmethod
    def commitment(job_key, provider, answer_hash, salt):
        return keccak(job_key + bytes.fromhex(provider[2:]) + answer_hash + salt)

    def commit_digest(self, job_key, provider, price, commitment):
        return self.digest(
            keccak(encode(["bytes32", "bytes32", "address", "uint256", "bytes32"], [COMMIT_TYPEHASH, job_key, provider, price, commitment]))
        )

    def reveal_digest(self, job_key, provider, price, answer_hash, salt, counterparty):
        return self.digest(
            keccak(
                encode(
                    ["bytes32", "bytes32", "address", "uint256", "bytes32", "bytes32", "bytes32"],
                    [REVEAL_TYPEHASH, job_key, provider, price, answer_hash, salt, counterparty],
                )
            )
        )

    def _answer_digest(self, typehash, job_key, price, c_a, c_b, answer_hash):
        return self.digest(
            keccak(
                encode(
                    ["bytes32", "bytes32", "uint256", "bytes32", "bytes32", "bytes32"],
                    [typehash, job_key, price, c_a, c_b, answer_hash],
                )
            )
        )

    def mid_digest(self, job_key, price, c_a, c_b, answer_hash):
        return self._answer_digest(MID_TYPEHASH, job_key, price, c_a, c_b, answer_hash)

    def trusted_digest(self, job_key, price, c_a, c_b, answer_hash):
        return self._answer_digest(TRUSTED_TYPEHASH, job_key, price, c_a, c_b, answer_hash)


def build_job(signer, nonce, now, h_a, h_b, h_t, reveal_deadline=None, sig=sign, parties=None, mid=None, h_m=None,
              max_flat=MAX_FLAT_FEE):
    """A fully signed settlement tuple. A None answer means that provider committed and did not reveal
    (A, B) or did not answer (mid, trusted). `mid` is the job's mid provider account; None: no middle rung."""
    caller, pa, pb, tp = parties or (CALLER, PA, PB, TP)
    auth = (
        caller.address, nonce, to_checksum_address(OUSD), pa.address, pb.address,
        mid.address if mid else ZERO_ADDR, tp.address,
        b"arith".ljust(32, b"\0"), keccak(text=f"spec-{nonce}"),
        PRICE_A, PRICE_B, PRICE_M if mid else 0, PRICE_T, FEE_BPS, max_flat, BUDGET_MID if mid else BUDGET,
        reveal_deadline if reveal_deadline is not None else now + 3600, now + 86400,
    )
    jk = signer.job_key(auth)
    hidden = keccak(text="never revealed")
    salt_a, salt_b = keccak(b"saltA" + jk), keccak(b"saltB" + jk)
    c_a = signer.commitment(jk, pa.address, h_a or hidden, salt_a)
    c_b = signer.commitment(jk, pb.address, h_b or hidden, salt_b)
    if h_a:
        part_a = (PRICE_A, h_a, salt_a, ZERO32)
        sig_a = sig(pa, signer.reveal_digest(jk, pa.address, PRICE_A, h_a, salt_a, c_b))
    else:
        part_a = (PRICE_A, ZERO32, ZERO32, c_a)
        sig_a = sig(pa, signer.commit_digest(jk, pa.address, PRICE_A, c_a))
    if h_b:
        part_b = (PRICE_B, h_b, salt_b, ZERO32)
        sig_b = sig(pb, signer.reveal_digest(jk, pb.address, PRICE_B, h_b, salt_b, c_a))
    else:
        part_b = (PRICE_B, ZERO32, ZERO32, c_b)
        sig_b = sig(pb, signer.commit_digest(jk, pb.address, PRICE_B, c_b))
    if h_m:
        mid_part = (PRICE_M, h_m)
        sig_m = sig(mid, signer.mid_digest(jk, PRICE_M, c_a, c_b, h_m))
    else:
        mid_part, sig_m = (0, ZERO32), b""
    if h_t:
        trusted = (PRICE_T, h_t)
        sig_t = sig(tp, signer.trusted_digest(jk, PRICE_T, c_a, c_b, h_t))
    else:
        trusted, sig_t = (0, ZERO32), b""
    return (auth, *part_a, *part_b, *mid_part, *trusted, sig(caller, signer.digest(jk)), sig_a, sig_b, sig_m, sig_t)


def calldata_gas(data_hex):
    raw = bytes.fromhex(data_hex[2:])
    zeros = raw.count(0)
    return {"bytes": len(raw), "zero": zeros, "nonzero": len(raw) - zeros, "gas_16_4": 4 * zeros + 16 * (len(raw) - zeros)}


def main():
    net = sys.argv[1] if len(sys.argv) > 1 else "testnet"
    url, chain_id = NETWORKS[net]
    out_path = ROOT / "gas" / f"tempo-{chain_id}.json"
    if "--out" in sys.argv:
        out_path = Path(sys.argv[sys.argv.index("--out") + 1])
    rpc = Rpc(url)
    assert int(rpc("eth_chainId", []), 16) == chain_id
    block = rpc("eth_getBlockByNumber", ["latest", False])
    now = int(block["timestamp"], 16)
    base_fee = int(block.get("baseFeePerGas", "0x0"), 16)

    art = json.load(open(ROOT / "out/WorkSettlement.sol/WorkSettlement.json"))
    proxy_art = json.load(open(ROOT / "out/ERC1967Proxy.sol/ERC1967Proxy.json"))
    impl_code = art["bytecode"]["object"]
    runtime_size = len(art["deployedBytecode"]["object"]) // 2 - 1

    owner_nonce = int(rpc("eth_getTransactionCount", [OWNER.address, "latest"]), 16)
    impl = to_checksum_address(keccak(rlp.encode([bytes.fromhex(OWNER.address[2:]), owner_nonce]))[12:])
    proxy = to_checksum_address(keccak(rlp.encode([bytes.fromhex(OWNER.address[2:]), owner_nonce + 1]))[12:])
    init = sel("initialize(address,address,uint256,uint256)") + encode(
        ["address", "address", "uint256", "uint256"], [OWNER.address, OWNER.address, FEE_BPS, 3600]
    )
    proxy_code = proxy_art["bytecode"]["object"] + encode(["address", "bytes"], [impl, init]).hex()
    signer = Signer(chain_id, proxy)
    token = to_checksum_address(OUSD)

    calls, labels = [], []

    times = {}

    def add(label, frm, to, data, at=None, pin=False):
        labels.append(label)
        c = {"from": frm, "input": data}
        if pin:
            # The reserve derives a channel's expiringNonceHash from the enclosing transaction. Pin the
            # fields the node would otherwise default from the (simulated) base fee, so that the hash,
            # and with it the channel id, is the same in every pass of this script.
            c.update({"gas": hex(2_000_000), "maxFeePerGas": hex(100 * 10**9), "maxPriorityFeePerGas": hex(10**9)})
        if to:
            c["to"] = to
        if at is not None:
            times[len(calls)] = at
        calls.append(c)

    def simulate(n=None):
        # One simulated block per call: a Tempo block has a 30M general gas lane, which the whole
        # sequence would exceed. State carries from block to block.
        chosen = calls[:n] if n else calls
        # Once a call pins a block time, every later block needs an explicit, increasing time.
        stamps, t = {}, None
        for i in range(len(chosen)):
            if i in times:
                t = times[i]
            elif t is not None:
                t += 1
            if t is not None:
                stamps[i] = t
        res = rpc(
            "eth_simulateV1",
            [
                {
                    "blockStateCalls": [
                        dict({"calls": [c]}, **({"blockOverrides": {"time": hex(stamps[i])}} if i in stamps else {}))
                        for i, c in enumerate(chosen)
                    ],
                    "validation": False,
                },
                "latest",
            ],
            timeout=180,
        )
        return [blk["calls"][0] for blk in res]

    # ---- setup inside the simulation
    add("setup: holder sends OUSD to the throwaway caller", HOLDER, OUSD, call_data("transfer(address,uint256)", ["address", "uint256"], [CALLER.address, 60_000_000]))
    add("deploy implementation", OWNER.address, None, impl_code)
    add("deploy ERC1967Proxy + initialize", OWNER.address, None, proxy_code)
    add("owner: setTokenAllowed", OWNER.address, proxy, call_data("setTokenAllowed(address,bool)", ["address", "bool"], [token, True]))
    add("owner: setTrustedProvider", OWNER.address, proxy, call_data("setTrustedProvider(address,bool)", ["address", "bool"], [TP.address, True]))
    add("owner: setMidProvider", OWNER.address, proxy, call_data("setMidProvider(address,bool)", ["address", "bool"], [MP.address, True]))
    # On Tempo the first transaction of an account pays for creating its nonce slot (about 250k gas).
    # Do that here so that the measured calls below do not include it.
    for name, acct in (("relayer", RELAYER), ("caller", CALLER), ("providerA", PA), ("providerB", PB), ("trusted", TP), ("mid", MP)):
        add(f"setup: first transaction ever of a new account ({name}): empty call to itself", acct.address, acct.address, "0x")
    add("baseline: empty call to an account (intrinsic cost)", RELAYER.address, RELAYER.address, "0x")
    add("baseline: 1024 non-zero calldata bytes", RELAYER.address, RELAYER.address, "0x" + "11" * 1024)
    add("baseline: 1024 zero calldata bytes", RELAYER.address, RELAYER.address, "0x" + "00" * 1024)
    salt = keccak(text="vw-sim-salt")
    open_data = call_data(
        "open(address,address,address,uint96,bytes32,address)",
        ["address", "address", "address", "uint96", "bytes32", "address"],
        [proxy, ZERO_ADDR, token, 20_000_000, salt, ZERO_ADDR],
    )
    add("channel open, payer's first (reserve precompile, called by the caller)", CALLER.address, RESERVE, open_data, pin=True)
    n_open = len(calls)

    # ---- pass 1: learn the transaction-derived expiringNonceHash of the open
    first = simulate(n_open)
    for lab, c in zip(labels, first):
        if int(c["status"], 16) != 1:
            raise SystemExit(f"setup call failed: {lab}: {c.get('error')} {c.get('returnData')}")
    opened = [l for l in first[-1]["logs"] if l["address"].lower() == RESERVE]
    assert len(opened) == 1, first[-1]["logs"]
    channel_id = bytes.fromhex(opened[0]["topics"][1][2:])
    _op, _tok, _signer, _salt, nonce_hash, _dep = decode(
        ["address", "address", "address", "bytes32", "bytes32", "uint96"], bytes.fromhex(opened[0]["data"][2:])
    )
    desc = (CALLER.address, proxy, ZERO_ADDR, token, salt, ZERO_ADDR, nonce_hash)
    local_id = keccak(
        encode(
            ["address", "address", "address", "address", "bytes32", "address", "bytes32", "address", "uint256"],
            [*desc, to_checksum_address(RESERVE), chain_id],
        )
    )
    reserve_domain = keccak(
        encode(
            ["bytes32", "bytes32", "bytes32", "uint256", "address"],
            [DOMAIN_TYPEHASH, keccak(text="TIP20 Channel Reserve"), keccak(text="1"), chain_id, to_checksum_address(RESERVE)],
        )
    )

    def voucher(cumulative):
        d = keccak(b"\x19\x01" + reserve_domain + keccak(encode(["bytes32", "bytes32", "uint96"], [VOUCHER_TYPEHASH, channel_id, cumulative])))
        return sign(CALLER, d)

    node_digest = rpc("eth_call", [{"to": RESERVE, "data": call_data("getVoucherDigest(bytes32,uint96)", ["bytes32", "uint96"], [channel_id, 5_000_000])}, "latest"])
    local_digest = keccak(b"\x19\x01" + reserve_domain + keccak(encode(["bytes32", "bytes32", "uint96"], [VOUCHER_TYPEHASH, channel_id, 5_000_000])))
    parity = {
        "channelId_local_equals_node": local_id == channel_id,
        "voucherDigest_local_equals_node": "0x" + local_digest.hex() == node_digest,
        "expiringNonceHash": "0x" + nonce_hash.hex(),
    }
    assert parity["channelId_local_equals_node"] and parity["voucherDigest_local_equals_node"], parity

    def pull(label, cumulative, frm=RELAYER.address):
        add(label, frm, proxy, call_data(f"pull({DESC_T},uint96,bytes)", [DESC_T, "uint96", "bytes"], [desc, cumulative, voucher(cumulative)]))

    def settle(label, job):
        add(label, RELAYER.address, proxy, call_data(f"settle({SETTLEMENT_T})", [SETTLEMENT_T], [job]))

    def batch(label, jobs, strict=True):
        add(label, RELAYER.address, proxy, call_data(f"settleBatch({SETTLEMENT_T}[],bool)", [SETTLEMENT_T + "[]", "bool"], [jobs, strict]))

    def view(label, sig, types, args):
        add("view: " + label, RELAYER.address, proxy, call_data(sig, types, args))

    X, Y, Z = keccak(text="95095"), keccak(text="101"), keccak(text="777")
    nonce = iter(range(1, 10_000))

    def agreed(**kw):
        return build_job(signer, next(nonce), now, X, X, None, **kw)

    # ---- semantics probes on the real precompile
    add("probe: a stranger calls reserve.settle directly (must fail: NotPayeeOrOperator)", RELAYER.address, RESERVE,
        call_data(f"settle({DESC_T},uint96,bytes)", [DESC_T, "uint96", "bytes"], [desc, 1_000_000, voucher(1_000_000)]))
    pull("pull, first (creates the caller's credit slot; contract payee calls reserve.settle)", 5_000_000)
    pull("pull, later (credit slot exists)", 10_000_000)
    add("probe: same voucher again (must fail: AmountNotIncreasing)", RELAYER.address, proxy,
        call_data(f"pull({DESC_T},uint96,bytes)", [DESC_T, "uint96", "bytes"], [desc, 10_000_000, voucher(10_000_000)]))
    add("probe: voucher above the deposit (must fail: AmountExceedsDeposit)", RELAYER.address, proxy,
        call_data(f"pull({DESC_T},uint96,bytes)", [DESC_T, "uint96", "bytes"], [desc, 20_000_001, voucher(20_000_001)]))
    add("probe: voucher signed by another key (must fail: InvalidSignature)", RELAYER.address, proxy,
        call_data(f"pull({DESC_T},uint96,bytes)", [DESC_T, "uint96", "bytes"], [desc, 11_000_000, sign(PA, b"\x11" * 32)]))

    # ---- settlements
    first_job = build_job(signer, 0, now, X, X, None)
    view("authorizationDigest(job 0)", f"authorizationDigest({AUTH_T})", [AUTH_T], [first_job[0]])
    settle("settle, agreed, FIRST job of fresh parties (new slots: A, B, treasury credit, nonce word)", first_job)
    settle("settle, agreed, steady state", agreed())
    settle("settle, agreed, steady state, EIP-2098 compact signatures", agreed(sig=sign_compact))
    settle("settle, escalated, both revealed, trusted matches A, FIRST for the trusted provider (new slot)", build_job(signer, next(nonce), now, X, Y, X))
    settle("settle, escalated, both revealed, trusted matches A, steady state", build_job(signer, next(nonce), now, X, Y, X))
    settle("settle, escalated, both revealed, trusted matches neither, steady state", build_job(signer, next(nonce), now, Y, Z, X))
    settle("settle, escalated, B did not reveal (commit signature), trusted matches A", build_job(signer, next(nonce), now, X, None, X, reveal_deadline=now - 60))
    settle("settle, unresolved (no trusted answer after the window), nobody paid", build_job(signer, next(nonce), now, X, Y, None, reveal_deadline=now - 7200))
    # ---- the middle rung
    def mid_job(h_a, h_b, h_m, h_t, **kw):
        return build_job(signer, next(nonce), now, h_a, h_b, h_t, mid=MP, h_m=h_m, **kw)

    settle("settle, agreed, steady state, job that names a mid provider (not asked)", mid_job(X, X, None, None))
    settle("settle, mid-decided (mid matches A), FIRST for the mid provider (new slot)", mid_job(X, Y, X, None))
    settle("settle, mid-decided (mid matches A), steady state", mid_job(X, Y, X, None))
    settle("settle, mid-decided, B did not reveal (commit signature), mid matches A", mid_job(X, None, X, None, reveal_deadline=now - 60))
    settle("settle, full escalation: mid matches neither, trusted matches A, steady state", mid_job(X, Y, Z, X))
    settle("settle, full escalation: mid, trusted and A all equal (three payees), steady state", mid_job(X, Y, X, X))
    settle("settle, escalated on a mid job without a mid answer, trusted matches A", mid_job(X, Y, None, X))
    # ---- evidence: jobs whose trusted window ends at now + 6600; the probes that need a later block
    # time are at the end of the sequence.
    hidden = keccak(text="never revealed")

    def commitments(job, h_a, h_b):
        jk = signer.job_key(job[0])
        return (jk, signer.commitment(jk, PA.address, h_a or hidden, keccak(b"saltA" + jk)),
                signer.commitment(jk, PB.address, h_b or hidden, keccak(b"saltB" + jk)))

    job_posted = build_job(signer, next(nonce), now, X, Y, X, reveal_deadline=now + 3000)
    job_late = build_job(signer, next(nonce), now, X, Y, X, reveal_deadline=now + 3000)
    job_reveal = build_job(signer, next(nonce), now, X, None, None, reveal_deadline=now + 3000)
    jk_p, ca_p, cb_p = commitments(job_posted, X, Y)
    post_t = f"postTrustedAnswer({AUTH_T},uint256,bytes32,bytes32,bytes32,bytes)"
    post_tt = [AUTH_T, "uint256", "bytes32", "bytes32", "bytes32", "bytes"]
    add("postTrustedAnswer by a third party (new evidence slot)", RELAYER.address, proxy,
        call_data(post_t, post_tt, [job_posted[0], PRICE_T, ca_p, cb_p, X, job_posted[I_TRUSTED_SIG]]))
    job_mid_posted = mid_job(X, Y, X, None, reveal_deadline=now + 3000)
    job_mid_late = mid_job(X, Y, X, None, reveal_deadline=now + 3000)
    jk_m, ca_m, cb_m = commitments(job_mid_posted, X, Y)
    post_m = f"postMidAnswer({AUTH_T},uint256,bytes32,bytes32,bytes32,bytes)"
    add("postMidAnswer by a third party (new evidence slot)", RELAYER.address, proxy,
        call_data(post_m, post_tt, [job_mid_posted[0], PRICE_M, ca_m, cb_m, X, job_mid_posted[I_MID_SIG]]))
    # B revealed X for job_reveal (the settler will claim it did not): it posts the reveal itself.
    jk_r, ca_r, _ = commitments(job_reveal, X, None)
    salt_b_r = keccak(b"saltB" + jk_r)
    cb_r = signer.commitment(jk_r, PB.address, X, salt_b_r)
    add("postReveal by provider B (new evidence slot)", PB.address, proxy,
        call_data(f"postReveal({AUTH_T},uint256,bytes32,bytes32,uint256,bytes32,bytes,bytes,bytes)",
                  [AUTH_T, "uint256", "bytes32", "bytes32", "uint256", "bytes32", "bytes", "bytes", "bytes"],
                  [job_reveal[0], PRICE_B, X, salt_b_r, PRICE_A, ca_r,
                   sign(PB, signer.reveal_digest(jk_r, PB.address, PRICE_B, X, salt_b_r, ca_r)),
                   sign(PB, signer.commit_digest(jk_r, PB.address, PRICE_B, cb_r)),
                   sign(PA, signer.commit_digest(jk_r, PA.address, PRICE_A, ca_r))]))
    batch("settleBatch, 1 agreed job", [agreed()])
    batch("settleBatch, 10 agreed jobs", [agreed() for _ in range(10)])
    batch("settleBatch, 50 agreed jobs", [agreed() for _ in range(50)])
    batch("settleBatch, 10 escalated jobs (trusted matches A)", [build_job(signer, next(nonce), now, X, Y, X) for _ in range(10)])
    batch("settleBatch, 10 mid-decided jobs (mid matches A)", [mid_job(X, Y, X, None) for _ in range(10)])
    batch("settleBatch, 10 full escalations (mid matches neither, trusted matches A)", [mid_job(X, Y, Z, X) for _ in range(10)])
    bad = list(agreed())
    bad[I_SIG_B] = sign(PB, b"\x22" * 32)
    batch("settleBatch non-strict, 10 jobs of which 1 has a bad signature", [agreed() for _ in range(9)] + [tuple(bad)], strict=False)
    word2 = build_job(signer, 256, now, X, X, None)
    settle("settle, agreed, steady parties, first nonce of a NEW bitmap word (every 256 jobs)", word2)
    jobs10 = [agreed() for _ in range(10)]
    add("pullAndSettleBatch, 1 voucher + 10 agreed jobs", RELAYER.address, proxy,
        call_data(f"pullAndSettleBatch({PULL_T}[],{SETTLEMENT_T}[],bool)", [PULL_T + "[]", SETTLEMENT_T + "[]", "bool"],
                  [[(desc, 12_000_000, voucher(12_000_000))], jobs10, True]))

    # ---- deposit caps (inflows only). The caller holds far more than 1 unit of credit.
    def caps(label, per_account, per_token):
        add(f"owner: setCaps({per_account}, {per_token}) {label}", OWNER.address, proxy,
            call_data("setCaps(uint256,uint256)", ["uint256", "uint256"], [per_account, per_token]))

    pasb = f"pullAndSettleBatch({PULL_T}[],{SETTLEMENT_T}[],bool)"
    pasb_t = [PULL_T + "[]", SETTLEMENT_T + "[]", "bool"]
    caps("(first: new slot)", 1, 0)
    add("probe: pull above the account cap (must fail: AccountCapExceeded)", RELAYER.address, proxy,
        call_data(f"pull({DESC_T},uint96,bytes)", [DESC_T, "uint96", "bytes"], [desc, 13_000_000, voucher(13_000_000)]))
    add("probe: strict pullAndSettleBatch with that voucher (must fail: AccountCapExceeded)", RELAYER.address, proxy,
        call_data(pasb, pasb_t, [[(desc, 13_000_000, voucher(13_000_000))], [agreed()], True]))
    add("pullAndSettleBatch non-strict, 1 voucher refused by the account cap + 10 agreed jobs (jobs settle)", RELAYER.address, proxy,
        call_data(pasb, pasb_t, [[(desc, 13_000_000, voucher(13_000_000))], [agreed() for _ in range(10)], False]))
    n_capped_batch = len(calls) - 1
    settle("settle, agreed, steady state, caps set far below the credits (settlement does not read them)", agreed())
    add("withdraw, provider B, part of its credit, caps set far below it", PB.address, proxy,
        call_data("withdraw(address,uint256,address)", ["address", "uint256", "address"], [token, 1_000, to_checksum_address(HOLDER)]))
    add("setup: approve for the capped deposits", CALLER.address, OUSD, call_data("approve(address,uint256)", ["address", "uint256"], [proxy, 10]))
    add("probe: deposit above the account cap (must fail: AccountCapExceeded)", CALLER.address, proxy,
        call_data("deposit(address,uint256)", ["address", "uint256"], [token, 1]))
    caps("", 0, 1)
    add("probe: deposit above the total cap (must fail: TotalCapExceeded)", CALLER.address, proxy,
        call_data("deposit(address,uint256)", ["address", "uint256"], [token, 1]))
    add("probe: pull above the total cap (must fail: TotalCapExceeded)", RELAYER.address, proxy,
        call_data(f"pull({DESC_T},uint96,bytes)", [DESC_T, "uint96", "bytes"], [desc, 13_000_000, voucher(13_000_000)]))
    caps("(both set, neither binding)", 10**12, 10**12)
    pull("pull, later, both caps set and not binding (the refused voucher, now accepted)", 13_000_000)
    caps("(off again)", 0, 0)

    # ---- money out
    wd = "withdraw(address,uint256,address)"
    wt = ["address", "uint256", "address"]
    add("withdraw, provider A, part of its credit, to itself (no OUSD balance yet: new token slot)", PA.address, proxy, call_data(wd, wt, [token, 1_000, PA.address]))
    add("withdraw, provider A, part of its credit, to itself (existing OUSD holder)", PA.address, proxy, call_data(wd, wt, [token, 1_000, PA.address]))
    add("withdraw, provider B, part of its credit, to an existing OUSD holder", PB.address, proxy, call_data(wd, wt, [token, 1_000, to_checksum_address(HOLDER)]))
    view("trusted credit before its full withdrawal", "creditOf(address,address)", ["address", "address"], [token, TP.address])
    n_tp_credit = len(calls) - 1
    add("withdraw, trusted provider, ALL of its credit (clears the slot), to an existing holder", TP.address, proxy, None)
    n_tp_withdraw = len(calls) - 1
    add("closeChannel by the caller (capture = settled; reserve refunds the rest)", CALLER.address, proxy,
        call_data(f"closeChannel({DESC_T},uint96,uint96,bytes)", [DESC_T, "uint96", "uint96", "bytes"], [desc, 13_000_000, 13_000_000, b""]))
    add("channel open, same payer again (payer holds a storage credit from the close)", CALLER.address, RESERVE, open_data.replace(salt.hex(), keccak(text="salt-2").hex()), pin=True)
    # Unilateral close of the second channel, with simulated block times.
    opened_second = len(calls) - 1
    add("placeholder: requestClose", CALLER.address, RESERVE, "0x", at=now + 2000)
    add("placeholder: withdraw early", CALLER.address, RESERVE, "0x", at=now + 2000 + 898)
    add("placeholder: pull in grace", RELAYER.address, proxy, "0x", at=now + 2000 + 899)
    add("placeholder: withdraw", CALLER.address, RESERVE, "0x", at=now + 2000 + 900)
    add("deposit: approve (token precompile)", CALLER.address, OUSD, call_data("approve(address,uint256)", ["address", "uint256"], [proxy, 1_000_000]))
    add("deposit(token, amount)", CALLER.address, proxy, call_data("deposit(address,uint256)", ["address", "uint256"], [token, 1_000_000]))
    add("lock(token, until) by the caller", CALLER.address, proxy, call_data("lock(address,uint256)", ["address", "uint256"], [token, now + 86400]))
    add("probe: caller withdraw while locked (must fail: CreditIsLocked)", CALLER.address, proxy, call_data(wd, wt, [token, 1, CALLER.address]))
    # ---- flat per-job fee
    def flat(value, label=""):
        add(f"owner: setFlatFee({value}){label}", OWNER.address, proxy, call_data("setFlatFee(uint256)", ["uint256"], [value]))

    settle("settle, agreed, steady state, flat fee zero (reference for the next row)", agreed())
    flat(FLAT_FEE)
    settle(f"settle, agreed, steady state, flat fee {FLAT_FEE}", agreed())
    n_flat_job = len(calls) - 1
    settle(f"settle, mid-decided (mid matches A), steady state, flat fee {FLAT_FEE}", mid_job(X, Y, X, None))
    settle(f"settle, unresolved, flat fee {FLAT_FEE} set (charges nothing)", build_job(signer, next(nonce), now, X, Y, None, reveal_deadline=now - 7200))
    batch(f"settleBatch, 10 agreed jobs, flat fee {FLAT_FEE}", [agreed() for _ in range(10)])
    batch(f"settleBatch, 50 agreed jobs, flat fee {FLAT_FEE}", [agreed() for _ in range(50)])
    add("probe: job whose caller signed maxFlatFee 0 (must fail: FlatFeeAboveMax)", RELAYER.address, proxy,
        call_data(f"settle({SETTLEMENT_T})", [SETTLEMENT_T], [agreed(max_flat=0)]))
    flat(0, " (off again)")

    # ---- evidence probes, after the trusted window of the three evidence jobs (now + 6600)
    def without_trusted(job):
        j = list(job)
        j[I_PRICE_T], j[I_TRUSTED_HASH], j[I_TRUSTED_SIG] = 0, ZERO32, b""
        return tuple(j)

    def without_mid(job):
        j = list(job)
        j[I_PRICE_MID], j[I_MID_HASH], j[I_MID_SIG] = 0, ZERO32, b""
        return tuple(j)

    add("probe: unresolved although a trusted answer was posted (must fail: TrustedAnswerPosted)", RELAYER.address, proxy,
        call_data(f"settle({SETTLEMENT_T})", [SETTLEMENT_T], [without_trusted(job_posted)]), at=now + 7000)
    add("probe: trusted answer first shown after its window (must fail: TrustedAnswerLate)", RELAYER.address, proxy,
        call_data(f"settle({SETTLEMENT_T})", [SETTLEMENT_T], [job_late]))
    add("probe: postTrustedAnswer after the window (must fail: TrustedWindowPassed)", RELAYER.address, proxy,
        call_data(post_t, post_tt, [job_late[0], PRICE_T, *commitments(job_late, X, Y)[1:], X, job_late[I_TRUSTED_SIG]]))
    # The settler claims B did not reveal, with B's signed commit to the commitment B's posted reveal opens.
    claim = list(job_reveal)
    claim[I_COMMIT_B] = cb_r
    claim[I_SIG_B] = sign(PB, signer.commit_digest(jk_r, PB.address, PRICE_B, cb_r))
    claim[I_SIG_A] = sign(PA, signer.reveal_digest(jk_r, PA.address, PRICE_A, X, keccak(b"saltA" + jk_r), cb_r))
    add("probe: unresolved claiming a posted reveal is missing (must fail: EvidenceContradicts)", RELAYER.address, proxy,
        call_data(f"settle({SETTLEMENT_T})", [SETTLEMENT_T], [tuple(claim)]))
    add("probe: unresolved although a mid answer was posted (must fail: MidAnswerPosted)", RELAYER.address, proxy,
        call_data(f"settle({SETTLEMENT_T})", [SETTLEMENT_T], [without_mid(job_mid_posted)]))
    add("probe: mid answer first shown after the window (must fail: MidAnswerLate)", RELAYER.address, proxy,
        call_data(f"settle({SETTLEMENT_T})", [SETTLEMENT_T], [job_mid_late]))
    add("probe: postMidAnswer after the window (must fail: TrustedWindowPassed)", RELAYER.address, proxy,
        call_data(post_m, post_tt, [job_mid_late[0], PRICE_M, *commitments(job_mid_late, X, Y)[1:], X, job_mid_late[I_MID_SIG]]))
    settle("settle, mid-decided, after the window, with the posted mid answer", job_mid_posted)
    settle("settle, unresolved, after the window, job with a mid provider (two evidence slots read)", without_mid(job_mid_late))
    settle("settle, escalated, after the window, with the posted trusted answer", job_posted)
    settle("settle, unresolved, after the window (one evidence slot read)", without_trusted(job_late))
    for who, acct in (("caller", CALLER), ("providerA", PA), ("providerB", PB), ("mid", MP), ("trusted", TP), ("treasury", OWNER)):
        view(f"creditOf({who})", "creditOf(address,address)", ["address", "address"], [token, acct.address])
    view("totalCredit(OUSD)", "totalCredit(address)", ["address"], [token])
    add("view: OUSD.balanceOf(settlement)", RELAYER.address, OUSD, call_data("balanceOf(address)", ["address"], [proxy]))
    add("view: OUSD.balanceOf(caller)", RELAYER.address, OUSD, call_data("balanceOf(address)", ["address"], [CALLER.address]))

    # The trusted provider's full-withdraw amount and the second channel's expiringNonceHash are only
    # known from the simulation: two passes.
    calls[n_tp_withdraw]["input"] = call_data(wd, wt, [token, 0, to_checksum_address(HOLDER)])
    res = simulate()
    tp_credit = int(res[n_tp_credit]["returnData"], 16)
    calls[n_tp_withdraw]["input"] = call_data(wd, wt, [token, tp_credit, to_checksum_address(HOLDER)])
    log2 = [l for l in res[opened_second]["logs"] if l["address"].lower() == RESERVE][0]
    id2 = bytes.fromhex(log2["topics"][1][2:])
    hash2 = decode(["address", "address", "address", "bytes32", "bytes32", "uint96"], bytes.fromhex(log2["data"][2:]))[4]
    desc2 = (CALLER.address, proxy, ZERO_ADDR, token, keccak(text="salt-2"), ZERO_ADDR, hash2)
    v2 = sign(CALLER, keccak(b"\x19\x01" + reserve_domain + keccak(encode(["bytes32", "bytes32", "uint96"], [VOUCHER_TYPEHASH, id2, 3_000_000]))))
    k = opened_second + 1
    labels[k] = "requestClose on the reserve by the payer (second channel)"
    calls[k]["input"] = call_data(f"requestClose({DESC_T})", [DESC_T], [desc2])
    labels[k + 1] = "probe: reserve.withdraw 898 s after requestClose (must fail: CloseNotReady)"
    calls[k + 1]["input"] = call_data(f"withdraw({DESC_T})", [DESC_T], [desc2])
    labels[k + 2] = "pull during the close grace period (899 s after requestClose)"
    calls[k + 2]["input"] = call_data(f"pull({DESC_T},uint96,bytes)", [DESC_T, "uint96", "bytes"], [desc2, 3_000_000, v2])
    labels[k + 3] = "reserve.withdraw by the payer 900 s after requestClose (refunds deposit - settled)"
    calls[k + 3]["input"] = call_data(f"withdraw({DESC_T})", [DESC_T], [desc2])
    res = simulate()
    log2b = [l for l in res[opened_second]["logs"] if l["address"].lower() == RESERVE][0]
    assert log2["data"] == log2b["data"], "the second channel's expiringNonceHash changed between passes"

    # ---- report
    rows, ok = [], True
    for lab, c, call in zip(labels, res, calls):
        status = int(c["status"], 16)
        must_fail = lab.startswith("probe:") and "must fail" in lab
        row = {"label": lab, "gasUsed": int(c["gasUsed"], 16), "status": status, "calldata": calldata_gas(call["input"])}
        if status != 1:
            row["returnData"] = c.get("returnData")
            row["error"] = c.get("error")
            expected = lab.split("must fail: ")[-1].rstrip(")") if must_fail else None
            # The node names precompile errors; an error of our own contract shows only as its selector.
            rejected = sel("SettlementRejected(bytes32,uint8)").hex()
            own = {
                "CreditIsLocked": sel("CreditIsLocked(uint256)").hex(),
                "TrustedWindowPassed": sel("TrustedWindowPassed()").hex(),
                # SettlementRejected(jobKey, reason): the reason is the last word of the error data.
                "EvidenceContradicts": rejected, "TrustedAnswerLate": rejected, "TrustedAnswerPosted": rejected,
                "MidAnswerLate": rejected, "MidAnswerPosted": rejected, "FlatFeeAboveMax": rejected,
                "AccountCapExceeded": sel("AccountCapExceeded(uint256,uint256)").hex(),
                "TotalCapExceeded": sel("TotalCapExceeded(uint256,uint256)").hex(),
            }
            reason = {
                "EvidenceContradicts": 17, "TrustedAnswerLate": 18, "TrustedAnswerPosted": 19,
                "MidAnswerLate": 24, "MidAnswerPosted": 25, "FlatFeeAboveMax": 26,
            }.get(expected)
            if reason is not None and not json.dumps(row["error"]).rstrip('"}').endswith(f"{reason:064x}"):
                row["UNEXPECTED"] = True
                ok = False
            if expected and expected not in json.dumps(row["error"]) and own.get(expected, "?") not in json.dumps(row["error"]):
                row["UNEXPECTED"] = True
                ok = False
        if lab.startswith("view:"):
            row["returnData"] = c.get("returnData")
        if (status == 1) == must_fail:
            ok = False
            row["UNEXPECTED"] = True
        rows.append(row)

    def find(prefix):
        return next(r for r in rows if r["label"].startswith(prefix))

    def ret(prefix):
        return int(find(prefix)["returnData"], 16)

    opened2 = [l for l in res[n_open - 1]["logs"] if l["address"].lower() == RESERVE]
    parity["expiringNonceHash_same_in_second_simulation"] = opened2[0]["data"] == opened[0]["data"]
    credits = {k: ret(f"view: creditOf({k})") for k in ("caller", "providerA", "providerB", "mid", "trusted", "treasury")}
    balance = ret("view: OUSD.balanceOf(settlement)")
    parity["sum_of_credits_equals_token_balance"] = sum(credits.values()) == balance
    parity["totalCredit_equals_token_balance"] = ret("view: totalCredit(OUSD)") == balance
    # The capped voucher inside the non-strict batch: one PullRejected, no Pulled, ten JobSettled.
    topics = [l["topics"][0] for l in res[n_capped_batch]["logs"] if l["address"].lower() == proxy.lower()]
    count = lambda sig: topics.count("0x" + keccak(text=sig).hex())
    job_settled = "JobSettled(bytes32,address,address,address,address,address,address,bytes32,bytes32,bytes32,uint256,uint256,uint256)"
    parity["capped_pull_in_batch_rejected_and_jobs_settled_as_expected"] = (
        count("PullRejected(address,address,uint256)") == 1 and count("Pulled(address,address,uint256,uint256)") == 0
        and count(job_settled) == 10
    )
    # The flat-fee job's event: the last data word is the flat fee, and the fee in the result word
    # (bits 196..255) is the percentage fee of an agreed job (446) plus it.
    flat_log = [l for l in res[n_flat_job]["logs"] if l["topics"][0] == "0x" + keccak(text=job_settled).hex()][0]
    words = bytes.fromhex(flat_log["data"][2:])
    parity["flat_fee_in_event_as_expected"] = (
        int.from_bytes(words[-32:], "big") == FLAT_FEE and int.from_bytes(words[8 * 32:9 * 32], "big") >> 196 == 446 + FLAT_FEE
    )
    # 60 in; channel 1: 20 deposited, 13 pulled, 7 refunded by closeChannel; channel 2: 20 deposited,
    # 3 pulled in the grace period, 17 refunded by the unilateral withdraw; 1 deposited directly.
    # The caller's transactions pay their gas fee in a stablecoin, which the simulation deducts from
    # the same balance, so the balance is a little below the expected figure.
    shortfall = 60_000_000 - 13_000_000 - 3_000_000 - 1_000_000 - ret("view: OUSD.balanceOf(caller)")
    parity["caller_fee_units_deducted_in_simulation"] = shortfall
    parity["caller_token_balance_as_expected"] = 0 <= shortfall < 20_000

    # Signature verifier precompile, read-only.
    probe_digest = keccak(text="verifier probe")
    good = sign(PA, probe_digest)

    def verifier(sig_bytes, who):
        try:
            out = rpc("eth_call", [{"to": "0x5165300000000000000000000000000000000000", "data": call_data("verify(address,bytes32,bytes)", ["address", "bytes32", "bytes"], [who, probe_digest, sig_bytes])}, "latest"])
            return int(out, 16)
        except RuntimeError as e:
            return "reverted: " + str(e)[:160]

    parity["verifier_valid_secp256k1"] = verifier(good, PA.address)
    parity["verifier_wrong_signer"] = verifier(good, PB.address)
    parity["verifier_garbage"] = verifier(b"\x01" * 65, PA.address)
    parity["authorizationDigest_local_equals_contract"] = find("view: authorizationDigest")["returnData"] == "0x" + signer.digest(signer.job_key(first_job[0])).hex()
    b10, b50 = find("settleBatch, 10 agreed")["gasUsed"], find("settleBatch, 50 agreed")["gasUsed"]
    summary = {
        "network": net, "chainId": chain_id, "rpc": url, "block": int(block["number"], 16), "timestamp": now,
        "baseFeePerGas": base_fee, "client": rpc("web3_clientVersion", []),
        "implementation": impl, "proxy": proxy, "runtimeBytes": runtime_size,
        "batchMarginalPerJob_agreed": (b50 - b10) / 40,
        "credits": credits, "settlementTokenBalance": balance, "parity": parity, "allAsExpected": ok,
        "rows": rows,
    }
    out_path.parent.mkdir(parents=True, exist_ok=True)
    json.dump(summary, open(out_path, "w"), indent=1)

    floor, cap = 0.6e9, 12e9
    print(f"{net} chain {chain_id} block {summary['block']} base fee {base_fee / 1e9} gwei, client {summary['client']}")
    print(f"proxy {proxy}  implementation {impl}  runtime {runtime_size} bytes")
    print(f"{'gas':>10}  {'USD floor':>10}  {'USD cap':>10}  {'bytes':>6}  call")
    for r in rows:
        if r["label"].startswith("view:"):
            continue
        flag = "" if r["status"] == 1 else f"   [reverted: {(r.get('error') or {}).get('message')}]"
        if r.get("UNEXPECTED"):
            flag += "   <<< UNEXPECTED"
        g = r["gasUsed"]
        print(f"{g:>10}  {g * floor / 1e18:>10.6f}  {g * cap / 1e18:>10.6f}  {r['calldata']['bytes']:>6}  {r['label']}{flag}")
    print(f"batch marginal per agreed job: {(b50 - b10) / 40:.0f} gas")
    print("credits", credits, "token balance", balance)
    print("parity", parity)
    print("wrote", out_path)
    required = [k for k in parity if k.endswith(("_node", "_contract", "_simulation", "_balance", "_expected"))]
    if not ok or not all(parity[k] for k in required):
        raise SystemExit("some call did not behave as expected")


if __name__ == "__main__":
    main()
