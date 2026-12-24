"""What a new provider needs around `provider_cli serve`: a config, a trial of its model, a check of its
public endpoint before it registers, and its money out of the contract.

    vw-provider init      --name N --model M --base-url URL --family F --price-usd P --public-endpoint URL
    vw-provider probe     --config provider.json    # asks the model five questions with known answers
    vw-provider register  --config provider.json    # checks the public endpoint first, then registers
    vw-provider earnings  --config provider.json    # approval, credit at the contract, wallet balance
    vw-provider withdraw  --config provider.json --to 0x... [--amount-usd N] [--yes]

`init` reads the market's chain, contract, token and task classes from its public `GET /v1/info` and
writes two files that it never overwrites: `provider.json`, which holds no secret, and
`provider-secrets.json` (mode 600), which holds the provider's signing key and its access token. The
key owns whatever the provider earns, so losing the file loses the money.

`withdraw` is the only command that sends a transaction. It prints what it is about to do and sends
nothing without `--yes`.
"""

from __future__ import annotations

import json
import os
import re
import secrets
import stat
import time
from collections.abc import Callable, Mapping
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from .canonical import canonical
from .provider_server import ModelAccess, ModelFailure
from .settlement import from_hex, to_hex, word
from .settlement_backend import TEMPO_MAINNET, RpcError, selector
from .signers import Signer

DEFAULT_API = "https://api.impolite.io"
PUBLIC_RPC = {TEMPO_MAINNET: "https://rpc.tempo.xyz", 42431: "https://rpc.moderato.tempo.xyz"}
KEY_NAME, TOKEN_NAME = "VW_PROVIDER_KEY", "VW_PROVIDER_ACCESS_TOKEN"
UNIT = 1_000_000  # base units in a dollar: the settlement token has 6 decimals
SLOW_SECONDS = 5.0
LOOPBACK = ("127.0.0.1", "localhost")

# Small versions of the work the market sees: one checkable answer each.
PROBES = (
    ("What is 17 + 25? Answer with the number only.", "42"),
    (
        "An invoice has 3 items at 12.50 each and 10% tax on the total. What is the total with tax? Answer with a "
        + "number with two decimals.",
        "41.25",
    ),
    (
        "Which SKU matches 'blue cotton t-shirt, size M'? Catalog: 4101 = red cotton t-shirt M; 4102 = blue cotton "
        + "t-shirt L; 4103 = blue cotton t-shirt M; 4104 = blue wool jumper M. Answer with the SKU only.",
        "4103",
    ),
    ("Write the word 'settle' backwards. Answer with the word only.", "elttes"),
    (
        "A payment limit is 50 USD a day. 20 USD and 25 USD were paid today. May a payment of 10 USD go through? "
        + "Answer yes or no.",
        "no",
    ),
)


class SetupError(Exception):
    """Says what is wrong and what to do about it."""


def usd_units(text: str) -> int:
    """A dollar amount as base units. Exact: an amount below one base unit is refused, not rounded."""
    try:
        units = Decimal(text) * UNIT
    except InvalidOperation:
        raise SetupError(f"{text!r} is not an amount in dollars") from None
    if not units.is_finite() or units <= 0 or units != units.to_integral_value():
        raise SetupError(f"{text!r} must be above zero, with at most 6 decimals")
    return int(units)


def _say(line: str) -> None:
    print(line, flush=True)  # shown at once even through a pipe: a model can take minutes


def usd(units: int) -> str:
    return f"${Decimal(units) / UNIT:.6f}"


def load_config(path: Path, env: Mapping[str, str]) -> tuple[dict[str, Any], dict[str, str]]:
    """The config, and the environment with the values of its `secrets_file` (beside the config) filled in.
    A variable that is set in the environment wins."""
    config = json.loads(path.read_text())
    if not isinstance(config, dict):
        raise SetupError("the config must be a JSON object")
    merged = dict(env)
    if config.get("secrets_file"):
        file = path.parent / str(config["secrets_file"])
        if os.name == "posix" and stat.S_IMODE(file.stat().st_mode) & 0o077:
            raise SetupError(f"{file} can be read by other users: run chmod 600 {file}")
        held = json.loads(file.read_text())
        if not isinstance(held, dict) or not all(isinstance(value, str) for value in held.values()):
            raise SetupError(f"{file} must be a JSON object of names and strings")
        merged = {**held, **merged}
    return config, merged


# ---- init -------------------------------------------------------------------------------------------


def init(
    directory: Path, *, api: str, name: str, model: str, base_url: str, family: str, price_usd: str, public_endpoint: str,
    api_key_env: str | None = None, usd_per_mtok_in: float = 0.0, usd_per_mtok_out: float = 0.0, port: int = 8101,
    rpc_url: str | None = None, http: Any = None,
) -> tuple[Path, Path, str]:  # fmt: skip
    """Writes the two files. Returns their paths and the new provider's address."""
    import httpx

    from .provider_protocol import PROTOCOL
    from .signers import LocalSigner

    min_price = usd_units(price_usd)
    if not name.strip() or len(name.strip()) > 40:
        raise SetupError("--name must have 1 to 40 characters")
    try:
        info = (http or httpx).get(api.rstrip("/") + "/v1/info", timeout=20).json()
        chain_id, protocol = int(info["chain_id"]), info["provider_protocol"]
        market = {
            "settlement": to_hex(from_hex(info["settlement"], 20)), "token": to_hex(from_hex(info["token"], 20)),
            "fee_bps": int(info["fee_bps"]), "task_classes": [str(name) for name in info["task_classes"]],
        }  # fmt: skip
    except Exception as error:  # noqa: BLE001 - unreachable, not JSON, or not a market
        raise SetupError(f"{api} did not describe a market ({type(error).__name__}): is it the right address?") from None
    if protocol != PROTOCOL:
        raise SetupError(f"{api} speaks {protocol}, this client {PROTOCOL}: install the latest version")
    rpc_url = rpc_url or PUBLIC_RPC.get(chain_id)
    if not rpc_url:
        raise SetupError(f"no public node is known for chain {chain_id}: pass --rpc-url")
    access: dict[str, Any] = {
        "kind": "openai", "base_url": base_url, "model": model,
        "usd_per_mtok_in": usd_per_mtok_in, "usd_per_mtok_out": usd_per_mtok_out, "max_tokens": 1024,
        "bare_answer": True,
    }  # fmt: skip
    if api_key_env:
        access["api_key_env"] = api_key_env
    config = {
        "secrets_file": "provider-secrets.json", "key_env": KEY_NAME, "access_token_env": TOKEN_NAME,
        "allow_mainnet": chain_id == TEMPO_MAINNET, "chain_id": chain_id, **market, "roles": ["low_cost"],
        "name": name.strip(), "family": family, "listen": {"host": "127.0.0.1", "port": port}, "public_endpoint": public_endpoint.rstrip("/"),
        "relayer": api.rstrip("/"), "rpc_url": rpc_url, "bid": {"min_price": min_price}, "access": access,
    }  # fmt: skip
    config_file, secrets_file = directory / "provider.json", directory / "provider-secrets.json"
    for file in (config_file, secrets_file):
        if file.exists():
            raise SetupError(f"{file} exists and is left as it is: use another --dir, or edit it by hand")
    key = "0x" + secrets.token_bytes(32).hex()
    held = {KEY_NAME: key, TOKEN_NAME: secrets.token_urlsafe(32)}
    directory.mkdir(parents=True, exist_ok=True)
    with os.fdopen(os.open(secrets_file, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "w") as out:
        out.write(json.dumps(held, indent=1) + "\n")
    config_file.write_text(json.dumps(config, indent=1) + "\n")
    return config_file, secrets_file, to_hex(LocalSigner(key).address)


# ---- probe ------------------------------------------------------------------------------------------


def probe(access: ModelAccess, out: Callable[[str], None] = _say, clock: Callable[[], float] = time.monotonic) -> bool:
    """Asks the model the probe questions, one after the other. True when at least four answers are right."""
    right, times = 0, []
    out(f"asking the model {len(PROBES)} questions; the first can be slow while the model loads")
    for question, expected in PROBES:
        began = clock()
        try:
            answer = canonical(access.answer(question, "default").text).decode()
            good = answer.lower() == expected
            note = "right" if good else f"WRONG: {answer[:60]!r}, expected {expected!r}"
        except ModelFailure as failure:
            good, note = False, f"NO ANSWER: {failure}"
        times.append(clock() - began)
        right += good
        out(f"  {times[-1]:5.1f} s  {note}")
    typical = sorted(times)[len(times) // 2]
    out(f"{right} of {len(PROBES)} right, {typical:.1f} s for a typical answer")
    if typical > SLOW_SECONDS:
        out(f"slow: the market goes on with the first providers to answer; aim for under {SLOW_SECONDS:.0f} s")
    return right >= len(PROBES) - 1


# ---- register ---------------------------------------------------------------------------------------


def check_endpoint(endpoint: str, info: Mapping[str, Any], access_token: str, task_class: str, http: Any = None) -> None:
    """Calls the public endpoint as the relayer will and says what is wrong with it. The relayer itself
    gives one answer for every failure, on purpose, so the reason has to be found from this side."""
    import httpx

    http = http or httpx
    parts = urlsplit(endpoint)
    if parts.scheme != "https" and not (parts.scheme == "http" and parts.hostname in LOOPBACK):
        raise SetupError(f"public_endpoint is {endpoint!r}: it must be an https URL")
    try:
        response = http.get(endpoint + "/v1/provider", timeout=20)
    except Exception as error:  # noqa: BLE001 - DNS, TLS, refused, timeout
        raise SetupError(
            f"{endpoint} cannot be reached ({type(error).__name__}): is `serve` running, and does the tunnel or "
            "proxy lead to its port?"
        ) from None
    try:
        found = response.json()
    except ValueError:
        found = None
    if response.status_code != 200 or not isinstance(found, dict):
        raise SetupError(f"{endpoint}/v1/provider answered {response.status_code}: it leads to something other than `serve`")
    wrong = [name for name in ("address", "chain_id", "settlement", "token") if found.get(name) != info[name]]
    if wrong:
        raise SetupError(f"{endpoint} serves another provider or config: {', '.join(wrong)} differ from this config")
    headers = {"Authorization": f"Bearer {access_token}"}
    quote = http.post(endpoint + "/v1/quote", json={"task_class": task_class}, headers=headers, timeout=20)
    if quote.status_code == 401:
        raise SetupError("`serve` runs with another access token than this config: restart it, then register again")
    if quote.status_code != 200:
        raise SetupError(f"{endpoint}/v1/quote answered {quote.status_code}: {quote.text[:200]}")


# ---- earnings and withdraw ----------------------------------------------------------------------------


def approval(relayer: str, address: str, http: Any = None) -> str:
    import httpx

    try:
        listed = (http or httpx).get(relayer.rstrip("/") + "/v1/providers", timeout=20).json()["providers"]
    except Exception as error:  # noqa: BLE001
        return f"unknown, the market could not be read ({type(error).__name__})"
    return "approved" if any(row["address"] == address for row in listed) else "not approved (yet), so no jobs"


def wallet_balance(rpc: Any, token: bytes, account: bytes) -> int:
    call = {"to": to_hex(token), "data": to_hex(selector("balanceOf(address)") + word(account))}
    return int(rpc("eth_call", [call, "latest"]), 16)


def withdraw(
    rpc: Any, reader: Any, signer: Signer, token: bytes, to: str, amount: int | None, send: bool,
    out: Callable[[str], None] = _say, sleep: Callable[[float], None] = time.sleep,
) -> str | None:  # fmt: skip
    """Moves the provider's credit from the contract to `to`. With `send` False, or when anything is wrong,
    nothing is signed. Returns the transaction hash. By default one base unit stays behind, which keeps the
    account's storage in place and makes the next credit cheaper on Tempo."""
    if not re.fullmatch(r"0x[0-9a-fA-F]{40}", to) or int(to, 16) == 0:
        raise SetupError(f"--to must be an address, not {to!r}")
    credit = reader.credit_of(token, signer.address)
    amount = credit - 1 if amount is None else amount
    if amount <= 0 or amount > credit:
        raise SetupError(f"nothing to withdraw at that amount: the contract holds {usd(credit)} for this provider")
    data = selector("withdraw(address,uint256,address)") + word(token) + word(amount) + word(from_hex(to, 20))
    sender, contract = to_hex(signer.address), to_hex(reader.address)
    request = {"from": sender, "to": contract, "data": to_hex(data)}
    try:
        rpc("eth_call", [request, "latest"])
        estimate = int(rpc("eth_estimateGas", [request]), 16)
        base_fee = int(rpc("eth_getBlockByNumber", ["latest", False]).get("baseFeePerGas", "0x0"), 16)
        priority = int(rpc("eth_maxPriorityFeePerGas", []), 16)
        nonce = int(rpc("eth_getTransactionCount", [sender, "pending"]), 16)
    except RpcError as error:
        raise SetupError(f"the withdrawal would fail, nothing was sent: {error}") from None
    tempo = reader.chain_id in PUBLIC_RPC
    gas, max_fee = estimate * 13 // 10 + (90_000 if tempo else 0), 2 * base_fee + priority
    out(f"withdraw {usd(amount)} of {usd(credit)} from {contract} to {to}, chain {reader.chain_id}")
    if tempo:  # gas is paid in the token itself, from the wallet, before the withdrawal arrives in it
        most = -(-gas * max_fee // 10**12)
        held = wallet_balance(rpc, token, signer.address)
        out(f"network fee at most {usd(most)}, paid from the provider's wallet, which holds {usd(held)}")
        if held < most:
            raise SetupError(f"send at least {usd(most - held)} of the token {to_hex(token)} to {sender} first, for the fee")
    if not send:
        out("nothing was sent: add --yes to send it")
        return None
    transaction: Any
    if tempo:
        from pytempo import Call, TempoTransaction  # type: ignore[import-untyped]

        transaction = TempoTransaction.create(
            chain_id=reader.chain_id, gas_limit=gas, max_fee_per_gas=max_fee, max_priority_fee_per_gas=priority,
            nonce=nonce, fee_token=to_hex(token), calls=(Call.create(to=contract, value=0, data=data),),
        )  # fmt: skip
    else:
        from eth_utils.address import to_checksum_address

        transaction = {
            "type": 2, "chainId": reader.chain_id, "nonce": nonce, "to": to_checksum_address(contract), "value": 0,
            "data": data, "gas": gas, "maxFeePerGas": max_fee, "maxPriorityFeePerGas": priority,
        }  # fmt: skip
    raw = to_hex(signer.sign_transaction(transaction))
    try:
        tx_hash = str(rpc("eth_sendRawTransaction", [raw]))
    except RpcError as error:
        raise SetupError(f"the node refused the transaction, nothing was withdrawn: {error}") from None
    out(f"sent {tx_hash}")
    for _ in range(120):
        receipt = rpc("eth_getTransactionReceipt", [tx_hash])
        if receipt is not None:
            if int(receipt["status"], 16) != 1:
                raise SetupError(f"transaction {tx_hash} was included and reverted: nothing was withdrawn")
            out("done")
            return tx_hash
        sleep(0.5)
    raise SetupError(f"transaction {tx_hash} was sent, but has no receipt after a minute: look it up before trying again")
