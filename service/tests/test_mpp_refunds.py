"""Market pricing of MPP answers, and the refunds that make it so. The buyer pays an escrow (the most the job
can cost at the providers' bids); the payment keeps what the job cost and the service sends the rest back from
the address the payment arrived at. The chain is `fake_mpp_rpc.FakeTempoNode`: the refund is a real signed
Tempo transaction that the fake node decodes and applies. Nothing is paid and nothing leaves the machine.
"""

from __future__ import annotations

import dataclasses
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import httpx
import pytest
from fake_mpp_rpc import FakeTempoNode
from market_harness import running_market
from test_benchmarks import KEY, setup_for
from test_market_api import AGREE, NOBODY, SPLIT_MID_WRONG, specs
from test_mpp_payments import CHAIN, OUSD, PAYER, RPC, Shop, run
from vw_client.benchmark_demo import demo_set
from vw_client.settlement_backend import RpcError

from vw_service.app import create_app
from vw_service.config import BenchmarkSettings, BillingSettings, ConfigError, MppSettings
from vw_service.market_api import MarketRuntime
from vw_service.mpp_gateway import EMPTY_REQUEST, MAX_REFUND_ATTEMPTS, MppGateway, PaymentLedger
from vw_service.mpp_refunds import DROP_AFTER_SECONDS, Refunder
from vw_service.sender import TEMPO_EXTRA_GAS, fee_micro

START = 200_000_000
FEE_CAP = 10**10  # max fee per gas; the fake node's base fee and priority are 1e9 each
# The fake node estimates 100,000 gas: the refund's gas limit, at max fee 2 x base + priority = 3e9.
REFUND_GAS = fee_micro(100_000 * 13 // 10 + 30_000 + TEMPO_EXTRA_GAS, 3 * 10**9)


def node_rpc(node: FakeTempoNode) -> Any:
    """The fake node as the refund sender's synchronous JSON-RPC function."""

    def call(method: str, params: list[Any]) -> Any:
        body = node.handle(httpx.Request("POST", RPC, json={"jsonrpc": "2.0", "id": 1, "method": method, "params": params})).json()
        if "error" in body:
            raise RpcError(str(body["error"]["message"]))
        return body["result"]

    return call


@dataclasses.dataclass
class RefundShop(Shop):
    refunder: Any = None
    recipient: str = ""


def refund_shop(tmp_path: Path, *, gas_usd: str = "0", **mpp_changes: Any) -> Iterator[RefundShop]:
    with running_market(tmp_path, specs(), task_classes=("arith", "trace")) as world:
        node = FakeTempoNode(CHAIN)
        node.mint(OUSD, str(PAYER.address), START)
        recipient = "0x" + world.caller.address.hex()  # payments arrive at the custodial key, which refunds
        mpp = MppSettings(
            recipient=recipient, currency=OUSD, chain_id=CHAIN, rpc_url=RPC, realm="service.test", auto_refund=True,
            **mpp_changes,
        )  # fmt: skip
        billing = BillingSettings(gas_nano_per_job=int(float(gas_usd) * 1e9))
        market = dataclasses.replace(world.settings.market, max_fee_per_gas=FEE_CAP)  # type: ignore[arg-type]
        settings = dataclasses.replace(
            world.settings, mpp=mpp, market=market, billing=billing, benchmark=BenchmarkSettings(price_micro=49_000_000),
            rate_per_ip_per_minute=100_000,
        )  # fmt: skip
        gateway = MppGateway(
            mpp, world.store.database, world.store.now, secret_key="k" * 32,
            http_client=httpx.AsyncClient(transport=httpx.MockTransport(node.handle)),
        )  # fmt: skip
        refunder = Refunder(mpp, market, gateway.ledger, world.store.database, node_rpc(node), world.caller, clock=world.store.now, receipt_wait=0.0)
        demo, runs = demo_set("orders"), []
        app = create_app(
            settings, market=MarketRuntime(world.relayer, world.caller), store=world.store,
            benchmark=setup_for(demo, KEY, runs), payments=gateway, refunds=refunder,
        )  # fmt: skip
        yield RefundShop(world, node, app, gateway, demo, runs, refunder=refunder, recipient=recipient)


@pytest.fixture
def shop(tmp_path: Path) -> Iterator[RefundShop]:
    yield from refund_shop(tmp_path)


def buy(shop: RefundShop, prompt: str) -> dict[str, Any]:
    async def scenario() -> dict[str, Any]:
        async with shop.stock_client() as client:
            response = await client.post("/v1/answers", json={"prompt": prompt, "task_class": "arith"})
        assert response.status_code in (200, 502), response.text
        return response.json()  # type: ignore[no-any-return]

    return run(scenario())  # type: ignore[no-any-return]


def payment(shop: RefundShop, payment_id: str) -> dict[str, Any]:
    async def scenario() -> dict[str, Any]:
        async with shop.plain_client() as plain:
            return (await plain.get(f"/v1/payments/{payment_id}")).json()  # type: ignore[no-any-return]

    return run(scenario())  # type: ignore[no-any-return]


# ---- what a job costs ------------------------------------------------------------------------------


def test_an_agreed_job_costs_the_cheap_pair_and_fees_and_an_escalated_job_costs_more(shop: RefundShop) -> None:
    escrow = shop.world.relayer.worst_case("arith")
    agreed = buy(shop, AGREE)
    escalated = buy(shop, SPLIT_MID_WRONG)
    assert (agreed["decided_by"], escalated["decided_by"]) == ("low_cost", "trusted")
    a, e = agreed["payment"], escalated["payment"]
    # Both paid the same escrow; each keeps only what its own job cost.
    assert a["amount"] == e["amount"] == str(escrow)
    roles_a = {line["role"] for line in a["cost"]["providers"]}
    roles_e = {line["role"] for line in e["cost"]["providers"]}
    assert roles_a == {"low_cost"} and len(a["cost"]["providers"]) == 2  # the two low-cost bids, nothing above
    assert roles_e == {"trusted"}  # the trusted provider decided; the low-cost pair and the mid were not paid
    pair = sum(int(line["paid"]) for line in a["cost"]["providers"])
    assert int(a["cost"]["amount"]) == agreed["charged"] >= pair + int(a["cost"]["flat_fee"])
    assert int(a["cost"]["amount"]) < int(e["cost"]["amount"]) == escalated["charged"] <= escrow
    # What comes back is the rest, less the refund transfer's own fee.
    for body in (agreed, escalated):
        owed = escrow - body["charged"]
        assert body["payment"]["refund"]["status"] == "owed" and body["payment"]["refund"]["amount"] == str(owed)
    shop.refunder.run_once()
    shop.refunder.run_once()
    for body in (agreed, escalated):
        row = payment(shop, body["payment"]["payment_id"])
        net = escrow - body["charged"] - REFUND_GAS
        assert row["refund"]["status"] == "sent" and row["refund"]["amount"] == str(net)
        assert row["refund"]["gas"] == str(REFUND_GAS) and row["refund"]["reference"] in shop.node.receipts
        assert row["kept"] == str(body["charged"] + REFUND_GAS) and row["status"] == "delivered"
    paid_in_all = escrow * 2
    kept = agreed["charged"] + escalated["charged"] + 2 * REFUND_GAS
    assert shop.node.balance(OUSD, shop.payer) == START - paid_in_all + (paid_in_all - kept)
    assert shop.node.balance(OUSD, shop.recipient) == kept


def test_never_below_cost_the_settlement_gas_the_flat_fee_leaves_uncovered_is_charged(tmp_path: Path) -> None:
    """With a settlement gas estimate above the contract's flat fee, the difference is in the escrow and in the
    cost; nothing the job cost the service is left out, and nothing is counted twice."""
    for shop in refund_shop(tmp_path, gas_usd="0.002"):  # 2000 base units of gas per job, flat fee 0 here
        flat = shop.world.backend.flat_fee()
        gas = 2_000 - flat
        assert gas > 0 and shop.world.relayer.worst_case("arith") + gas == int(buy(shop, AGREE)["payment"]["amount"])
        body = buy(shop, AGREE)
        cost = body["payment"]["cost"]
        assert cost["settlement_gas"] == str(gas) and int(cost["amount"]) == body["charged"] + gas
        shop.refunder.run_once()
        row = payment(shop, body["payment"]["payment_id"])
        assert int(row["kept"]) == body["charged"] + gas + REFUND_GAS  # every cost, and only the costs
        # A ledger that is told a cost above the escrow keeps the escrow and asks for nothing more.
        ledger = shop.gateway.ledger
        claimed = ledger.claim(reference="0x" + "42" * 32, challenge_id="c", product="answer", payer=shop.payer,
                               amount=1_000, currency=OUSD, chain_id=CHAIN)  # fmt: skip
        assert claimed is not None
        over = ledger.settle(claimed.payment_id, "rcpt_x", 5_000, {})
        assert (over.job_cost, over.refund_due, over.refund_state, over.kept) == (1_000, 0, None, 1_000)


# ---- the refund: once, and across restarts ----------------------------------------------------------


def test_a_refund_is_sent_once_however_often_the_sender_runs(shop: RefundShop) -> None:
    body = buy(shop, AGREE)
    before = len(shop.node.sent)
    for _ in range(4):
        shop.refunder.run_once()
        shop.app.state.answer_jobs.tick()  # the timer runs the sender too
    assert len(shop.node.sent) == before + 1
    row = payment(shop, body["payment"]["payment_id"])
    assert row["refund"]["status"] == "sent" and shop.node.sent[-1] == row["refund"]["reference"]
    # The operator cannot record a second, hand-sent refund over it.
    assert not shop.gateway.ledger.mark_refunded(body["payment"]["payment_id"], "0x" + "cd" * 32)


def test_a_refund_signed_before_a_restart_is_broadcast_again_byte_for_byte_and_sent_once(shop: RefundShop) -> None:
    body = buy(shop, AGREE)
    payment_id = body["payment"]["payment_id"]
    shop.node.hold = True  # the node takes the transaction and does not mine it
    shop.refunder.run_once()
    signed = shop.gateway.ledger.get(payment_id)
    assert signed is not None and signed.refund_state == "sending" and signed.refund_raw and signed.refund_nonce == 0
    # The process stops and the node forgets the transaction. A new process with the same database:
    shop.node.drop_pending()
    shop.node.hold = False
    after_restart = Refunder(
        shop.gateway.settings, shop.refunder.market, PaymentLedger(shop.world.store.database, shop.world.store.now),
        shop.world.store.database, node_rpc(shop.node), shop.world.caller, clock=shop.world.store.now, receipt_wait=0.0,
    )  # fmt: skip
    after_restart.run_once()  # the same bytes again: mined now
    after_restart.run_once()  # and confirmed
    row = shop.gateway.ledger.get(payment_id)
    assert row is not None and row.refund_state == "sent" and row.refund_reference == signed.refund_reference
    transfers_to_payer = [
        h for h in shop.node.sent if any(log["topics"][2].endswith(shop.payer[2:]) for log in shop.node.receipts[h]["logs"])
        and shop.node.receipts[h]["from"] == shop.recipient
    ]  # fmt: skip
    assert transfers_to_payer == [signed.refund_reference]
    assert shop.node.balance(OUSD, shop.payer) == START - int(body["payment"]["amount"]) + signed.refund_amount


def test_a_refund_whose_nonce_another_transaction_took_is_signed_again_only_after_the_wait(shop: RefundShop) -> None:
    body = buy(shop, AGREE)
    payment_id = body["payment"]["payment_id"]
    shop.node.hold = True
    shop.refunder.run_once()
    first = shop.gateway.ledger.get(payment_id)
    assert first is not None and first.refund_state == "sending"
    # Something else spends nonce 0 of the custodial key; the held refund can never be mined.
    shop.node.drop_pending()
    shop.node.hold = False
    shop.node.nonces[shop.recipient] = 1
    shop.refunder.run_once()  # too soon to believe it: nothing changes
    row = shop.gateway.ledger.get(payment_id)
    assert row is not None and row.refund_state == "sending"
    shop.world.clock.advance(DROP_AFTER_SECONDS + 1)
    shop.refunder.run_once()  # dropped: owed again, one attempt counted, signed again with nonce 1, and sent
    shop.refunder.run_once()
    row = shop.gateway.ledger.get(payment_id)
    assert row is not None and row.refund_state == "sent" and row.refund_attempts == 1 and row.refund_nonce == 1
    assert row.refund_reference != first.refund_reference and row.refund_reference in shop.node.receipts
    assert first.refund_reference not in shop.node.receipts  # the first one was never mined


def test_a_refund_that_reverts_is_owed_again_and_after_three_failures_left_for_the_operator(shop: RefundShop) -> None:
    body = buy(shop, AGREE)
    payment_id = body["payment"]["payment_id"]
    # The recipient's balance is gone (the operator moved it): every refund transfer reverts.
    shop.node.mint(OUSD, shop.recipient, -shop.node.balance(OUSD, shop.recipient))
    for _ in range(MAX_REFUND_ATTEMPTS + 2):
        shop.refunder.run_once()
    row = shop.gateway.ledger.get(payment_id)
    assert row is not None and row.refund_state == "owed" and row.refund_attempts == MAX_REFUND_ATTEMPTS
    assert shop.gateway.ledger.refunds_due() == []  # no longer tried automatically
    assert shop.node.balance(OUSD, shop.payer) == START - int(body["payment"]["amount"])  # nothing moved
    assert shop.gateway.ledger.mark_refunded(payment_id, "0x" + "ab" * 32)  # the operator's to send by hand


def test_no_answer_is_refunded_whole_less_the_transfer_fee_and_dust_is_kept(tmp_path: Path) -> None:
    for shop in refund_shop(tmp_path):
        body = buy(shop, NOBODY)
        assert body["payment"]["status"] == "refund_owed" and "sends it automatically" in body["notice"]
        shop.refunder.run_once()
        row = payment(shop, body["payment"]["payment_id"])
        assert row["status"] == "refunded" and row["refund"]["amount"] == str(int(row["amount"]) - REFUND_GAS)
        assert row["kept"] == str(REFUND_GAS) and row["refund"]["status"] == "sent"
        # A rest smaller than its own transfer's fee is not worth sending: it is kept, and says so.
        ledger = shop.gateway.ledger
        small = ledger.claim(reference="0x" + "43" * 32, challenge_id="c", product="answer", payer=shop.payer,
                             amount=10_000, currency=OUSD, chain_id=CHAIN)  # fmt: skip
        assert small is not None
        ledger.settle(small.payment_id, "rcpt_y", 10_000 - REFUND_GAS, {})
        sent = len(shop.node.sent)
        shop.refunder.run_once()
        kept = payment(shop, small.payment_id)
        assert kept["refund"]["status"] == "kept" and "may cost" in kept["refund"]["note"] and len(shop.node.sent) == sent
        assert kept["kept"] == "10000"
        # Under the dust limit it is kept at once, without asking the chain.
        dust = ledger.claim(reference="0x" + "44" * 32, challenge_id="c", product="answer", payer=shop.payer,
                            amount=10_000, currency=OUSD, chain_id=CHAIN)  # fmt: skip
        assert dust is not None and ledger.settle(dust.payment_id, "rcpt_z", 9_950, {}).refund_state == "kept"


def test_the_daily_refund_cap_holds_refunds_back(tmp_path: Path) -> None:
    for shop in refund_shop(tmp_path, refund_daily_cap=1_000):
        body = buy(shop, AGREE)
        summary = shop.refunder.run_once()
        assert summary["stopped"] == "the daily refund cap is reached"
        row = shop.gateway.ledger.get(body["payment"]["payment_id"])
        assert row is not None and row.refund_state == "owed" and row.refund_attempts == 0


def test_refunds_of_empty_requests_cannot_use_up_the_cap_of_real_purchases(tmp_path: Path) -> None:
    """Anyone can pay for empty requests in a loop; that must not hold back a customer's refund."""
    for shop in refund_shop(tmp_path, refund_daily_cap=300_000):  # empty requests: 30,000 of it

        async def empty(shop: RefundShop = shop) -> dict[str, Any]:
            async with shop.stock_client() as client:
                return (await client.post("/v1/answers", json={})).json()["error"]["payment"]  # type: ignore[no-any-return]

        nothing = [run(empty())["payment_id"] for _ in range(4)]
        real = buy(shop, AGREE)["payment"]["payment_id"]
        summaries = [shop.refunder.run_once() for _ in range(6)]
        states = [payment(shop, payment_id)["refund"]["status"] for payment_id in nothing]
        assert payment(shop, real)["refund"]["status"] == "sent" and real in summaries[0]["sent"]
        assert states.count("sent") == 3 and states.count("owed") == 1
        assert 0 < shop.gateway.ledger.refunded_since(0, EMPTY_REQUEST) <= 30_000
        assert summaries[-1]["stopped"] == "refunds of empty requests wait for the next UTC day"
        shop.world.clock.advance(86_400)
        shop.refunder.run_once()
        assert [payment(shop, payment_id)["refund"]["status"] for payment_id in nothing].count("owed") == 0


def test_one_payer_cannot_use_up_the_daily_refunds_of_the_others(tmp_path: Path) -> None:
    for shop in refund_shop(tmp_path, refund_daily_cap=100_000):
        ledger, other = shop.gateway.ledger, "0x" + "77" * 20

        def owed(tag: int, payer: str, ledger: Any = ledger) -> str:
            row = ledger.claim(reference="0x" + f"{tag:064x}", challenge_id=str(tag), product="answer", payer=payer,
                               amount=20_000, currency=OUSD, chain_id=CHAIN)  # fmt: skip
            assert row is not None
            ledger.owe_refund(row.payment_id, "the job ended with no answer")
            return str(row.payment_id)

        shop.node.mint(OUSD, shop.recipient, 1_000_000)
        flood = [owed(tag, shop.payer) for tag in range(1, 7)]
        shop.world.clock.advance(1)
        late = owed(99, other)
        for _ in range(10):
            shop.refunder.run_once()
        assert payment(shop, late)["refund"]["status"] == "sent"
        states = [payment(shop, one)["refund"]["status"] for one in flood]
        assert "sent" in states and "owed" in states
        shop.world.clock.advance(86_400)
        for _ in range(10):
            shop.refunder.run_once()
        assert [payment(shop, one)["refund"]["status"] for one in flood].count("sent") > states.count("sent")


def test_automatic_refunds_refuse_to_start_unless_the_custodial_key_owns_the_recipient(tmp_path: Path) -> None:
    for shop in refund_shop(tmp_path):
        other = dataclasses.replace(shop.gateway.settings, recipient="0x" + "5e" * 20)
        with pytest.raises(ConfigError, match="VW_MPP_RECIPIENT"):
            Refunder(other, shop.refunder.market, shop.gateway.ledger, shop.world.store.database, node_rpc(shop.node), shop.world.caller)
        no_cap = dataclasses.replace(shop.refunder.market, max_fee_per_gas=0)
        with pytest.raises(ConfigError, match="VW_MARKET_MAX_FEE_PER_GAS"):
            Refunder(shop.gateway.settings, no_cap, shop.gateway.ledger, shop.world.store.database, node_rpc(shop.node), shop.world.caller)
        mainnet = dataclasses.replace(shop.gateway.settings, chain_id=4217)
        with pytest.raises(ConfigError, match="VW_MARKET_ALLOW_MAINNET"):
            Refunder(mainnet, shop.refunder.market, shop.gateway.ledger, shop.world.store.database, node_rpc(shop.node), shop.world.caller)
        # The discovery document and /v1/info say refunds are automatic.
        info = shop.app.state.payments.describe()
        assert info["automatic_refunds"] is True and "automatically" in info["refunds"]
