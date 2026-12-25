"""Paying with a stock MPP client. The client here is pympp's own (`mpp.client.PaymentTransport` with the
Tempo `charge` method): it is given a URL and a body and nothing else, reads the 402, pays and retries. The
service runs in-process, the chain is `fake_mpp_rpc.FakeTempoNode`, the provider market is the localhost one
of `market_harness`, and benchmark models are scripted. Nothing is paid and nothing leaves the machine.
"""

from __future__ import annotations

import asyncio
import base64
import dataclasses
import json
import re
from collections.abc import Awaitable, Callable, Iterator
from pathlib import Path
from typing import Any

import httpx
import pytest
from fake_mpp_rpc import FakeTempoNode
from market_harness import TOKEN, Market, running_market
from mpp import Credential, Receipt
from mpp.client import PaymentTransport
from mpp.discovery import validate
from mpp.methods.tempo import TempoAccount
from mpp.methods.tempo import client as tempo_client
from test_benchmarks import KEY, setup_for
from test_market_api import AGREE, NOBODY, specs
from vw_client.benchmark_demo import demo_set
from vw_client.settlement import to_hex

from vw_service import admin
from vw_service.app import create_app
from vw_service.config import BenchmarkSettings, ConfigError, MppSettings, Settings
from vw_service.discovery import LISTING
from vw_service.market_api import MarketRuntime
from vw_service.mpp_gateway import MppGateway

CHAIN = 42431
OUSD = to_hex(TOKEN)
RECIPIENT = "0x" + "5e" * 20
RPC = "https://rpc.fake.test"
BASE = "https://service.test"
BENCHMARK_PRICE = 49_000_000
PAYER = TempoAccount.from_key("0x" + "11" * 32)  # a throwaway key that exists only on the fake chain


@dataclasses.dataclass
class Shop:
    world: Market
    node: FakeTempoNode
    app: Any
    gateway: MppGateway
    demo: Any
    benchmark_runs: list[int]
    seen: list[httpx.Request] = dataclasses.field(default_factory=list)  # every request the service received

    @property
    def payer(self) -> str:
        return str(PAYER.address).lower()

    def stock_client(self, before_paid_retry: Callable[[httpx.Request], Awaitable[httpx.Response | None]] | None = None) -> httpx.AsyncClient:
        """An httpx client with pympp's payment transport, as a buyer's agent would have it. The hook, for
        tests, runs when the client sends its paid retry; it may answer in the service's place."""
        inner = httpx.ASGITransport(app=self.app)
        shop = self

        class Wire(httpx.AsyncBaseTransport):
            async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
                await request.aread()
                shop.seen.append(request)
                if before_paid_retry is not None and request.headers.get("authorization", "").startswith("Payment "):
                    answered = await before_paid_retry(request)
                    if answered is not None:
                        return answered
                return await inner.handle_async_request(request)

        method = tempo_client.charge(
            account=PAYER, chain_id=CHAIN, rpc_url=RPC, currencies=[OUSD],
            http_client=httpx.AsyncClient(transport=httpx.MockTransport(self.node.handle)),
        )  # fmt: skip
        return httpx.AsyncClient(transport=PaymentTransport(methods=[method], inner=Wire()), base_url=BASE, timeout=60)

    def plain_client(self) -> httpx.AsyncClient:
        """No payment transport: what the service answers to a client that cannot pay."""
        return httpx.AsyncClient(transport=httpx.ASGITransport(app=self.app), base_url=BASE, timeout=60)

    def benchmark_body(self, count: int = 30) -> dict[str, Any]:
        task = {k: v for k, v in self.demo.task.items() if k != "catalog_file"}
        task["catalog"] = [{"id": item, "description": text} for item, text in self.demo.catalog]
        rows = [{k: v for k, v in row.items() if k != "kind"} for row in self.demo.rows[:count]]
        return {"task": task, "examples": rows, "current_cost_usd_per_call": "0.004"}

    def jobs(self) -> int:
        with self.world.store.database.begin(False) as con:
            return int(con.execute("SELECT COUNT(DISTINCT receipt_id) FROM market_jobs").fetchone()[0])


@pytest.fixture
def shop(tmp_path: Path) -> Iterator[Shop]:
    with running_market(tmp_path, specs(), task_classes=("arith", "trace")) as world:
        node = FakeTempoNode(CHAIN)
        node.mint(OUSD, str(PAYER.address), 200_000_000)
        mpp = MppSettings(recipient=RECIPIENT, currency=OUSD, chain_id=CHAIN, rpc_url=RPC, realm="service.test")
        settings = dataclasses.replace(world.settings, mpp=mpp, benchmark=BenchmarkSettings(price_micro=49_000_000), rate_per_ip_per_minute=100_000)
        gateway = MppGateway(
            mpp, world.store.database, world.store.now, secret_key="k" * 32,
            http_client=httpx.AsyncClient(transport=httpx.MockTransport(node.handle)),
        )  # fmt: skip
        demo, runs = demo_set("orders"), []
        app = create_app(
            settings, market=MarketRuntime(world.relayer, world.caller), store=world.store,
            benchmark=setup_for(demo, KEY, runs), payments=gateway,
        )  # fmt: skip
        yield Shop(world, node, app, gateway, demo, runs)


def run(scenario: Awaitable[Any]) -> Any:
    return asyncio.run(scenario)  # type: ignore[arg-type]


def capture() -> tuple[list[httpx.Request], Callable[[httpx.Request], Awaitable[httpx.Response | None]]]:
    """A hook that keeps the client's paid retry from reaching the service, so a test can send it itself."""
    held: list[httpx.Request] = []

    async def hook(request: httpx.Request) -> httpx.Response | None:
        held.append(request)
        return httpx.Response(200, json={"held": True})

    return held, hook


async def paid_request(shop: Shop, path: str, body: dict[str, Any]) -> tuple[bytes, str]:
    """Lets the stock client answer the 402 and pay on the fake chain, and returns (body, Authorization) of
    its paid retry without delivering it."""
    held, hook = capture()
    async with shop.stock_client(hook) as client:
        assert (await client.post(path, json=body)).json() == {"held": True}
    return held[0].content, held[0].headers["authorization"]


async def send(shop: Shop, path: str, content: bytes, authorization: str) -> httpx.Response:
    async with shop.plain_client() as client:
        return await client.post(path, content=content, headers={"Authorization": authorization, "Content-Type": "application/json"})


# ---- the two purchases, with a client that knows nothing but the URL --------------------------------


def test_a_stock_client_buys_an_answer_from_the_402_alone(shop: Shop) -> None:
    async def scenario() -> None:
        async with shop.stock_client() as client:
            response = await client.post("/v1/answers", json={"prompt": AGREE, "task_class": "arith"})
        body = response.json()
        assert response.status_code == 200, body
        assert (body["answer"], body["status"], body["custody"]) == ("42", "agreed", "custodial")
        # The 402 it was first answered with is a standard challenge, bound to the request's body.
        first, retry = shop.seen[0], shop.seen[1]
        assert "authorization" not in first.headers and retry.headers["authorization"].startswith("Payment ")
        price = int(body["payment"]["amount"])
        echoed = Credential.from_authorization(retry.headers["authorization"]).challenge
        assert echoed.realm == "service.test" and echoed.intent == "charge" and echoed.method == "tempo"
        # The amount paid is the escrow: the most the job can cost at current bids, with the flat fee. No margin.
        worst = shop.world.relayer.worst_case("arith")
        assert price == worst and worst > shop.world.backend.flat_fee() >= 0
        # The payer's transfer is on the chain, to the configured recipient, for exactly that amount.
        assert shop.node.balance(OUSD, RECIPIENT) == price and shop.node.balance(OUSD, shop.payer) == 200_000_000 - price
        payment = body["payment"]
        assert (payment["status"], payment["product"], payment["payer"]) == ("delivered", "answer", shop.payer)
        # It keeps what the job cost at market price; the rest of the escrow is a refund owed (sent by hand here:
        # this shop does not send refunds).
        assert payment["cost"]["amount"] == payment["cost"]["charged_by_contract"] == str(body["charged"])
        assert payment["kept"] == str(body["charged"]) and payment["refund"]["status"] == "owed"
        assert int(payment["refund"]["amount"]) == price - body["charged"] > 0 and payment["refund"]["to"] == shop.payer
        assert payment["reference"] == shop.node.sent[0] and payment["receipt_id"] == body["receipt_id"]
        # The standard receipt header, naming the same transfer, and our receipt with the payment on it.
        receipt = Receipt.from_payment_receipt(response.headers["payment-receipt"])
        assert (receipt.status, receipt.method, receipt.reference) == ("success", "tempo", shop.node.sent[0])
        async with shop.plain_client() as plain:
            ours = (await plain.get(f"/v1/receipts/{body['receipt_id']}")).json()
            assert ours["payment"]["payment_id"] == payment["payment_id"] and ours["proofs"]["jobs"]
            assert (await plain.get(payment["status_url"])).json() == payment
        # The job was signed and funded by the service's caller account, and counts as customer traffic.
        assert body["charged"] > 0 and body["charged"] <= worst
        with shop.world.store.database.begin(False) as con:
            assert con.execute("SELECT origin, custody, key_id FROM market_jobs").fetchall() == [("third_party", "custodial", None)]
        # The service only read from the chain: the one transaction was the payer's own.
        assert len(shop.node.sent) == 1 and shop.node.calls.count("eth_sendRawTransactionSync") == 1

    run(scenario())


def test_a_stock_client_buys_a_benchmark_and_reads_it_with_the_access_token(shop: Shop) -> None:
    async def scenario() -> None:
        async with shop.stock_client() as client:
            response = await client.post("/v1/benchmarks", json=shop.benchmark_body(30))
        queued = response.json()
        assert response.status_code == 202, queued
        assert queued["paid"] is True and queued["payment"]["amount"] == str(BENCHMARK_PRICE)
        assert queued["payment"]["product"] == "benchmark" and queued["payment"]["receipt_id"] == queued["id"]
        assert shop.node.balance(OUSD, RECIPIENT) == BENCHMARK_PRICE and shop.benchmark_runs == [30]
        assert Receipt.from_payment_receipt(response.headers["payment-receipt"]).reference == shop.node.sent[0]
        token = queued["access_token"]
        assert token.startswith("vwb_") and "api_key" not in queued
        async with shop.plain_client() as plain:
            done = (await plain.get(queued["status_url"], headers={"Authorization": f"Bearer {token}"})).json()
            assert (done["status"], done["paid"], done["report"]["counts"]["completed"]) == ("done", True, 30)
            assert done["payment"]["status"] == "delivered"
            page = await plain.get(queued["status_url"] + "?format=markdown", headers={"Authorization": f"Bearer {token}"})
            assert page.status_code == 200 and "Decision" in page.text
            info = (await plain.get("/v1/info")).json()
            assert info["benchmark"]["stats"]["paid"]["runs"] == 1 and info["benchmark"]["stats"]["unpaid"]["runs"] == 0
            assert info["benchmark"]["mpp"] is True and info["mpp"]["recipient"] == RECIPIENT
            deleted = await plain.delete(queued["status_url"], headers={"Authorization": f"Bearer {token}"})
            assert deleted.json() == {"id": queued["id"], "status": "deleted"}
        # Only the hash of the token is kept, and no API key was made for the buyer.
        row = shop.app.state.benchmarks.get(queued["id"])
        assert row.key_id == 0 and row.access_hash and token not in row.access_hash
        assert shop.world.store.list_keys() == []

    run(scenario())


def test_what_a_purchase_hands_out_is_not_a_credential_for_anything_else(shop: Shop) -> None:
    """The access token opens one benchmark; a receipt id and a payment id open one record each. None of
    them is an API key, on any route that takes one."""

    async def scenario() -> None:
        async with shop.stock_client() as client:
            first = (await client.post("/v1/benchmarks", json=shop.benchmark_body(20))).json()
            second = (await client.post("/v1/benchmarks", json=shop.benchmark_body(21))).json()
            answer = (await client.post("/v1/answers", json={"prompt": AGREE, "task_class": "arith"})).json()
        jobs, runs = shop.jobs(), list(shop.benchmark_runs)
        handed_out = {
            "access_token": first["access_token"], "benchmark_id": first["id"], "payment_id": first["payment"]["payment_id"],
            "receipt_id": answer["receipt_id"], "answer_payment_id": answer["payment"]["payment_id"],
        }  # fmt: skip
        keyed = [
            ("POST", "/v1/answers", {"prompt": AGREE, "task_class": "arith"}),
            ("POST", "/v1/benchmarks", shop.benchmark_body(5)),
            ("GET", "/v1/account", None),
            ("GET", f"/v1/receipts/{answer['receipt_id']}", None),
            ("GET", f"/v1/benchmarks/{second['id']}", None),
            ("DELETE", f"/v1/benchmarks/{second['id']}", None),
        ]
        async with shop.plain_client() as plain:
            for name, value in handed_out.items():
                for method, path, body in keyed:
                    response = await plain.request(method, path, json=body, headers={"Authorization": f"Bearer {value}"})
                    refused = response.json()["error"]["code"]
                    if name == "access_token" and "/v1/benchmarks/" in path:
                        # The token of one benchmark does not open another.
                        assert (response.status_code, refused) == (404, "not_found"), (name, method, path)
                    else:
                        assert (response.status_code, refused) == (401, "invalid_api_key"), (name, method, path)
            # Every route of the service: the token gets exactly what a made-up key gets, so no handler reads
            # it as anything but an invalid API key. The one exception is the route of its own benchmark.
            routes = [(m, r.path) for r in shop.app.routes for m in getattr(r, "methods", ()) if m in ("GET", "POST", "DELETE")]
            assert len(routes) > 15
            for method, template in routes:
                if template in ("/openapi.json", "/openapi-full.json", "/docs", "/redoc", "/docs/oauth2-redirect"):
                    continue
                path = template.replace("{benchmark_id}", second["id"]).replace("{", "").replace("}", "")
                answers = []
                for bearer in (first["access_token"], "vwk_" + "0" * 43):
                    response = await plain.request(method, path, json={}, headers={"Authorization": f"Bearer {bearer}"})
                    answers.append(response.status_code)
                if template == "/v1/benchmarks/{benchmark_id}":
                    assert answers == [404, 401], (method, template, answers)  # read as a token, and not this benchmark's
                else:
                    assert answers[0] == answers[1] and answers[0] not in (200, 201, 202) or answers == [200, 200], (method, template, answers)
                    assert answers[0] != 200 or method == "GET", (method, template)
            # It still opens its own benchmark, and nothing ran or was created by any of the refused requests.
            own = await plain.get(first["status_url"], headers={"Authorization": f"Bearer {first['access_token']}"})
            assert own.status_code == 200 and own.json()["id"] == first["id"]
            # A benchmark bought with a credential cannot be read with an API key either.
            _, raw = shop.world.store.create_key("someone")
            assert (await plain.get(first["status_url"], headers={"Authorization": f"Bearer {raw}"})).status_code == 404
        assert shop.jobs() == jobs and shop.benchmark_runs == runs

    run(scenario())


# ---- the 402 ---------------------------------------------------------------------------------------


def test_the_unpaid_request_gets_a_standard_challenge_and_nothing_runs(shop: Shop) -> None:
    async def scenario() -> None:
        async with shop.plain_client() as plain:
            response = await plain.post("/v1/answers", json={"prompt": AGREE, "task_class": "arith"})
            assert response.status_code == 402 and response.headers["cache-control"] == "no-store"
            header = response.headers["www-authenticate"]
            assert header.startswith("Payment ") and 'method="tempo"' in header and 'intent="charge"' in header
            assert 'realm="service.test"' in header and "digest=" in header and "expires=" in header
            problem = response.json()
            offer = problem["offer"]
            assert problem["status"] == 402 and problem["type"].endswith("/payment-required")
            assert (offer["recipient"], offer["currency"], offer["chain_id"], offer["product"]) == (RECIPIENT, OUSD, CHAIN, "answer")
            assert int(offer["amount"]) == shop.world.relayer.worst_case("arith")
            # The problem body says the amount is an escrow and what is finally charged.
            pricing = offer["pricing"]
            assert pricing["model"].startswith("the winning provider bids") and "escrow" in pricing["amount"]
            assert "agreed job pays the two low-cost providers only" in pricing["charged"] and pricing["rest"]
            # A request that could not run is refused before any price is asked.
            assert (await plain.post("/v1/answers", json={"prompt": AGREE, "task_class": "nope"})).status_code == 400
            assert (await plain.post("/v1/benchmarks", json=shop.benchmark_body(30) | {"budget_usd": "0"})).status_code == 422
            bench = await plain.post("/v1/benchmarks", json=shop.benchmark_body(30))
            assert bench.status_code == 402 and bench.json()["offer"]["amount"] == str(BENCHMARK_PRICE)
            assert "pricing" not in bench.json()["offer"]  # a benchmark has a fixed price
        assert shop.jobs() == 0 and shop.benchmark_runs == [] and shop.node.sent == [] and shop.gateway.ledger.listing() == []

    run(scenario())


def test_the_api_key_paths_still_work_next_to_mpp(shop: Shop) -> None:
    async def scenario() -> None:
        key_id, raw = shop.world.store.create_key("invoiced buyer")
        shop.world.store.credit(key_id, 1_000_000, "test")
        headers = {"Authorization": f"Bearer {raw}"}
        async with shop.plain_client() as plain:
            answer = await plain.post("/v1/answers", json={"prompt": AGREE, "task_class": "arith"}, headers=headers)
            assert answer.status_code == 200 and answer.json()["billed"] is True and "payment" not in answer.json()
            queued = (await plain.post("/v1/benchmarks", json=shop.benchmark_body(20), headers=headers)).json()
            assert queued["paid"] is False and "access_token" not in queued
            assert admin.main(["--db", shop.world.settings.database, "mark-benchmark-paid", "--id", queued["id"]]) == 0
            assert (await plain.get(queued["status_url"], headers=headers)).json()["paid"] is True
        assert shop.node.sent == [] and shop.gateway.ledger.listing() == []

    run(scenario())


# ---- replay, concurrency, price, forgery -----------------------------------------------------------


def test_a_credential_buys_one_job_however_often_and_however_fast_it_is_sent(shop: Shop) -> None:
    async def scenario() -> None:
        content, authorization = await paid_request(shop, "/v1/answers", {"prompt": AGREE, "task_class": "arith"})
        together = await asyncio.gather(*(send(shop, "/v1/answers", content, authorization) for _ in range(6)))
        statuses = sorted(r.status_code for r in together)
        assert statuses.count(200) == 1 and all(code in (402, 409) for code in statuses if code != 200), statuses
        again = await send(shop, "/v1/answers", content, authorization)
        assert again.status_code in (402, 409) and "answer" not in again.json()
        assert shop.jobs() == 1 and len(shop.gateway.ledger.listing()) == 1 and len(shop.node.sent) == 1
        # The same transfer does not pay for a different request either.
        other, _ = await paid_request(shop, "/v1/answers", {"prompt": "something else", "task_class": "arith"})
        assert (await send(shop, "/v1/answers", other, authorization)).status_code in (400, 402, 409)
        assert shop.jobs() == 1

    run(scenario())


def test_the_challenged_escrow_is_honoured_and_never_overspent_when_bids_rise_before_payment(shop: Shop) -> None:
    """The credential is held to its challenge's escrow. A job that would now cost more than that escrow is not
    run at the service's expense: it fails before any provider is paid, and the whole payment is owed back."""

    async def scenario() -> None:
        old = shop.world.relayer.worst_case("arith")

        async def price_rises(request: httpx.Request) -> httpx.Response | None:
            shop.world.backend.set_flat_fee(shop.world.backend.flat_fee() + 5_000)
            return None

        async with shop.stock_client(price_rises) as client:
            response = await client.post("/v1/answers", json={"prompt": AGREE, "task_class": "arith"})
        new = shop.world.relayer.worst_case("arith")
        assert new > old
        payment = response.json()["error"]["payment"]
        assert response.status_code == 502 and payment["amount"] == str(old) and payment["status"] == "refund_owed"
        assert payment["refund"]["amount"] == str(old) and payment["cost"]["amount"] == "0"
        assert shop.node.balance(OUSD, RECIPIENT) == old and shop.jobs() == 0
        async with shop.plain_client() as plain:
            fresh = await plain.post("/v1/answers", json={"prompt": AGREE, "task_class": "arith"})
            assert fresh.json()["offer"]["amount"] == str(new)

    run(scenario())


def edited(authorization: str, change: Callable[[dict[str, Any]], None]) -> str:
    token = authorization.split(" ", 1)[1]
    credential = json.loads(base64.urlsafe_b64decode(token + "=" * (-len(token) % 4)))
    change(credential)
    return "Payment " + base64.urlsafe_b64encode(json.dumps(credential, separators=(",", ":")).encode()).rstrip(b"=").decode()


def test_a_credential_is_refused_unless_the_service_signed_its_challenge_and_the_chain_shows_the_transfer(shop: Shop) -> None:
    async def scenario() -> None:
        body = {"prompt": AGREE, "task_class": "arith"}

        def cheaper(credential: dict[str, Any]) -> None:
            request = credential["challenge"]["request"]
            decoded = json.loads(base64.urlsafe_b64decode(request + "=" * (-len(request) % 4)))
            decoded["amount"] = "1"
            credential["challenge"]["request"] = base64.urlsafe_b64encode(json.dumps(decoded, separators=(",", ":")).encode()).rstrip(b"=").decode()

        def unknown_hash(credential: dict[str, Any]) -> None:
            credential["payload"]["hash"] = "0x" + "ab" * 32

        def lapsed(credential: dict[str, Any]) -> None:
            credential["challenge"]["expires"] = "2020-01-01T00:00:00+00:00"

        true_price = shop.world.relayer.worst_case("arith")
        for change in (cheaper, unknown_hash, lapsed):
            content, authorization = await paid_request(shop, "/v1/answers", body)
            assert Credential.from_authorization(authorization).payload["type"] == "hash"
            refused = await send(shop, "/v1/answers", content, edited(authorization, change))
            assert refused.status_code in (400, 402, 403, 503), (change.__name__, refused.status_code, refused.text)
            assert (refused.status_code == 503) == (change is unknown_hash)  # the node knows no such transfer
            assert "receipt_id" not in refused.text
            if refused.status_code == 402:
                # Whatever the forged credential claimed, the challenge that comes back is at the real price.
                assert refused.json()["offer"]["amount"] == str(true_price)
                from mpp import Challenge

                offered = Challenge.from_www_authenticate(refused.headers["www-authenticate"]).request
                assert int(offered["amount"]) == true_price
        # The chain says the transfer reverted, or was for less than the price: no job.
        content, authorization = await paid_request(shop, "/v1/answers", body)
        receipt = shop.node.receipts[shop.node.sent[-1]]
        kept = json.loads(json.dumps(receipt))
        receipt["status"] = "0x0"
        assert (await send(shop, "/v1/answers", content, authorization)).status_code == 402
        receipt.update(json.loads(json.dumps(kept)))
        for entry in receipt["logs"]:
            entry["data"] = "0x" + (1).to_bytes(32, "big").hex()
        assert (await send(shop, "/v1/answers", content, authorization)).status_code == 402
        # A body other than the one the challenge was written for is not paid for by it.
        receipt.update(json.loads(json.dumps(kept)))
        swapped = json.dumps({"prompt": "another question", "task_class": "arith"}).encode()
        assert (await send(shop, "/v1/answers", swapped, authorization)).status_code in (400, 402)
        assert shop.jobs() == 0 and shop.gateway.ledger.listing() == []
        # Untouched, the same credential is good.
        good = await send(shop, "/v1/answers", content, authorization)
        assert good.status_code == 200, good.text

    run(scenario())


# ---- paid and not delivered: a refund owed ---------------------------------------------------------


def test_no_answer_after_payment_records_a_refund_owed_and_says_so(shop: Shop, capsys: pytest.CaptureFixture[str]) -> None:
    async def scenario() -> dict[str, Any]:
        async with shop.stock_client() as client:
            response = await client.post("/v1/answers", json={"prompt": NOBODY, "task_class": "arith"})
        body = response.json()
        assert response.status_code == 200 and (body["answer"], body["status"], body["charged"]) == (None, "no_answer", 0)
        payment = body["payment"]
        assert payment["status"] == "refund_owed" and payment["refund"]["status"] == "owed"
        assert payment["refund"]["amount"] == payment["amount"] and payment["refund"]["to"] == shop.payer
        assert "not automatic" in body["notice"] and "operator sends it by hand" in body["notice"]
        assert payment["amount"] in body["notice"] and payment["status_url"] in body["notice"]
        assert payment["cost"]["amount"] == "0" and payment["kept"] == "0"
        assert "payment-receipt" in response.headers  # the payment did happen
        async with shop.plain_client() as plain:
            assert (await plain.get(payment["status_url"])).json()["refund"]["status"] == "owed"
            assert (await plain.get(f"/v1/receipts/{body['receipt_id']}")).json()["payment"]["refund"]["reason"] == "the job ended with no answer"
        # The service sent nothing: the payer's money is still with the recipient until the operator refunds it.
        assert shop.node.balance(OUSD, RECIPIENT) == int(payment["amount"]) and len(shop.node.sent) == 1
        return payment  # type: ignore[no-any-return]

    payment = run(scenario())
    db = ["--db", shop.world.settings.database]
    assert admin.main([*db, "list-mpp-payments", "--refunds"]) == 0
    listed = capsys.readouterr()
    assert payment["payment_id"] in listed.out and f"refund={payment['amount']}" in listed.out and f"to={shop.payer}" in listed.out
    assert f"refunds owed, base units: {payment['amount']}" in listed.err
    assert admin.main([*db, "mark-refund-paid", "--payment-id", payment["payment_id"], "--tx", "0x" + "CD" * 32]) == 0
    assert admin.main([*db, "mark-refund-paid", "--payment-id", payment["payment_id"], "--tx", "0x" + "cd" * 32]) == 2
    row = shop.gateway.ledger.get(payment["payment_id"])
    assert row is not None and row.public()["refund"] == payment["refund"] | {"status": "sent", "reference": "0x" + "cd" * 32}


def test_a_job_that_cannot_run_after_payment_is_a_refund_owed(shop: Shop, monkeypatch: pytest.MonkeyPatch) -> None:
    async def scenario() -> None:
        def broken(*args: Any, **kwargs: Any) -> Any:
            raise RuntimeError("providers unreachable")

        content, authorization = await paid_request(shop, "/v1/answers", {"prompt": AGREE, "task_class": "arith"})
        monkeypatch.setattr(shop.world.relayer, "answer_custodial", broken)
        response = await send(shop, "/v1/answers", content, authorization)
        error = response.json()["error"]
        assert response.status_code == 502 and error["code"] == "job_failed_after_payment"
        assert error["payment"]["status"] == "refund_owed" and "is recorded as owed" in error["message"]
        assert "providers unreachable" not in response.text and "payment-receipt" in response.headers
        # The credential is spent: sending it again does not run a job, and does not owe a second refund.
        monkeypatch.undo()
        assert (await send(shop, "/v1/answers", content, authorization)).status_code in (402, 409)
        (row,) = shop.gateway.ledger.listing(refunds_only=True)
        assert row.refund_amount == row.amount and shop.jobs() == 0

    run(scenario())


def test_a_paid_answer_past_the_deadline_is_202_with_the_receipt_and_then_delivered(shop: Shop, monkeypatch: pytest.MonkeyPatch) -> None:
    import threading

    gate, inner = threading.Event(), shop.world.relayer.answer_custodial

    def slow(*args: Any, **kwargs: Any) -> Any:
        assert gate.wait(30)
        return inner(*args, **kwargs)

    async def scenario() -> None:
        content, authorization = await paid_request(shop, "/v1/answers", {"prompt": AGREE, "task_class": "arith"})
        monkeypatch.setattr(shop.world.relayer, "answer_custodial", slow)
        monkeypatch.setattr(shop.app.state.answer_jobs, "_wait", 0.2)
        pending = await send(shop, "/v1/answers", content, authorization)
        body = pending.json()
        assert pending.status_code == 202, body
        assert body["status"] == "pending" and body["payment"]["status"] == "running"
        assert "payment-receipt" in pending.headers  # the payment was taken
        gate.set()
        async with shop.plain_client() as plain:
            for _ in range(1000):
                done = await plain.get(body["poll_url"])
                if done.status_code != 202:
                    break
                await asyncio.sleep(0.02)
        result = done.json()
        assert done.status_code == 200 and result["answer"] == "42" and result["payment"]["status"] == "delivered"
        assert "payment-receipt" in done.headers and shop.jobs() == 1

    run(scenario())


def test_a_paid_answer_whose_job_lost_its_process_is_a_refund_owed_on_the_timer(shop: Shop, monkeypatch: pytest.MonkeyPatch) -> None:
    """The ledger's reconcile runs right after each answer-job sweep: a payment whose job is still alive is
    left alone, and one whose job's process stopped becomes a refund owed within minutes, not at a restart."""
    import threading

    from vw_service.answer_jobs import STALE_SECONDS

    gate, inner = threading.Event(), shop.world.relayer.answer_custodial

    def slow(*args: Any, **kwargs: Any) -> Any:
        assert gate.wait(30)
        return inner(*args, **kwargs)

    async def scenario() -> None:
        jobs = shop.app.state.answer_jobs
        content, authorization = await paid_request(shop, "/v1/answers", {"prompt": AGREE, "task_class": "arith"})
        monkeypatch.setattr(shop.world.relayer, "answer_custodial", slow)
        monkeypatch.setattr(jobs, "_wait", 0.2)
        pending = (await send(shop, "/v1/answers", content, authorization)).json()
        payment_id = pending["payment"]["payment_id"]
        try:
            # Alive: this process renews the job's heartbeat on every pass, so the payment stays running.
            shop.world.clock.advance(STALE_SECONDS + 60)
            jobs.tick()
            row = shop.gateway.ledger.get(payment_id)
            assert row is not None and row.status == "running"
            # The process dies (another owner stops beating), and the next pass finds it, well before 900 s.
            with shop.world.store.database.begin(True) as con:
                con.execute("UPDATE answer_jobs SET owner = 'a-process-that-died' WHERE payment_id = ?", (payment_id,))
            shop.world.clock.advance(STALE_SECONDS + 1)
            jobs.tick()
            row = shop.gateway.ledger.get(payment_id)
            assert row is not None and (row.status, row.refund_amount) == ("refund_owed", row.amount)
            assert row.refund_reason == "the purchase was interrupted before it was delivered"
            assert row.finished_at is not None and row.finished_at - row.created_at < 900
            async with shop.plain_client() as plain:
                polled = await plain.get(pending["poll_url"])
                assert polled.status_code == 503 and polled.json()["error"]["code"] == "job_interrupted"
                assert (await plain.get(f"/v1/payments/{payment_id}")).json()["status"] == "refund_owed"
        finally:
            gate.set()
        # The old job finishing afterwards delivers nothing over the refund already recorded.
        for _ in range(500):
            if jobs._running == 0:
                break
            await asyncio.sleep(0.02)
        row = shop.gateway.ledger.get(payment_id)
        assert row is not None and row.status == "refund_owed"

    run(scenario())


def test_a_paid_benchmark_that_fails_or_is_cut_off_is_a_refund_owed(shop: Shop, monkeypatch: pytest.MonkeyPatch) -> None:
    async def scenario() -> None:
        def broken(task: Any, examples: Any) -> Any:
            raise RuntimeError("model keys missing")

        monkeypatch.setattr(shop.app.state.benchmarks, "finish", broken)
        async with shop.stock_client() as client:
            queued = (await client.post("/v1/benchmarks", json=shop.benchmark_body(10))).json()
        token = {"Authorization": f"Bearer {queued['access_token']}"}
        async with shop.plain_client() as plain:
            status = (await plain.get(queued["status_url"], headers=token)).json()
            assert status["status"] == "failed" and status["payment"]["status"] == "refund_owed"
            assert status["payment"]["refund"]["amount"] == str(BENCHMARK_PRICE)
        monkeypatch.undo()
        # A purchase cut off while it ran (a restart) is found by the next start, and by the admin list.
        claimed = shop.gateway.ledger.claim(
            reference="0x" + "77" * 32, challenge_id="c", product="answer", payer=shop.payer, amount=4_000, currency=OUSD, chain_id=CHAIN
        )
        assert claimed is not None and shop.gateway.ledger.reconcile() == 0  # still fresh: it may be running
        shop.world.clock.advance(901)
        assert shop.gateway.ledger.reconcile() == 1
        cut_off = shop.gateway.ledger.get(claimed.payment_id)
        assert cut_off is not None and (cut_off.status, cut_off.refund_amount) == ("refund_owed", 4_000)

    run(scenario())


# ---- discovery and configuration -------------------------------------------------------------------


def test_the_discovery_document_passes_the_directory_validator_and_matches_the_challenges(shop: Shop) -> None:
    async def scenario() -> None:
        async with shop.plain_client() as plain:
            served = await plain.get("/openapi.json")
            document = served.json()
            assert served.headers["cache-control"] == "public, max-age=60"
            assert validate(document) == []  # pympp's validator: structure, 402 responses, request bodies
            assert document["openapi"].startswith("3.1") and document["x-service-info"]["categories"] == ["ai", "compute"]
            # The directory links the listing to these: the brand's name and its documentation site.
            assert document["info"]["title"] == "Impolite API"
            assert document["x-service-info"]["docs"]["homepage"] == "https://impolite.io/docs/"
            for path, product, status in (("/v1/answers", "answer", "200"), ("/v1/benchmarks", "benchmark", "202")):
                operation = document["paths"][path]["post"]
                (offer,) = operation["x-payment-info"]["offers"]
                challenge = (await plain.post(path, json={"prompt": AGREE} if product == "answer" else shop.benchmark_body(5))).json()["offer"]
                assert (offer["method"], offer["intent"], offer["currency"]) == ("tempo", "charge", OUSD)
                assert offer["amount"] == challenge["amount"] and offer["amount"].isdigit() and offer["description"]
                assert operation["x-payment-info"]["recipient"] == challenge["recipient"] == RECIPIENT
                assert "402" in operation["responses"] and operation["requestBody"]
                assert operation["responses"][status]["content"]["application/json"]["schema"]["properties"]
            assert set(document["paths"]["/v1/answers"]["post"]["x-payment-info"]) >= {"offers", "dynamic"}
            full = (await plain.get("/openapi-full.json")).json()
            assert validate(full) == [] and "x-payment-info" not in full["paths"]["/v1/jobs"]["post"]
            assert "/openapi-full.json" in (await plain.get("/docs")).text

    run(scenario())


def test_the_discovery_document_has_what_mppscan_lists_an_endpoint_by(shop: Shop) -> None:
    async def scenario() -> None:
        async with shop.plain_client() as plain:
            document = (await plain.get("/openapi.json")).json()
            info = document["info"]
            assert "POST /v1/answers" in info["x-guidance"] and "@" in info["contact"]["email"] and info["description"]
            relayer = shop.world.relayer
            escrow = max(relayer.worst_case(name) for name in ("arith", "trace"))
            least = min(relayer.best_case(name) for name in ("arith", "trace"))
            assert 0 < least < escrow
            answers = document["paths"]["/v1/answers"]["post"]
            payment = answers["x-payment-info"]
            assert payment["protocols"] == [{"mpp": {"method": "tempo", "intent": "charge", "currency": OUSD}}]
            price = payment["price"]
            assert (price["currency"], price["mode"]) == ("USD", "dynamic")
            assert [float(price[k]) * 1e6 for k in ("min", "max")] == pytest.approx([least, escrow])
            benchmark = document["paths"]["/v1/benchmarks"]["post"]["x-payment-info"]["price"]
            assert benchmark == {"mode": "fixed", "currency": "USD", "amount": "49.000000"}
            # Every operation says how it is opened: paid, with an API key, or by anyone.
            assert "security" not in answers and document["components"]["securitySchemes"]["apiKey"]["scheme"] == "bearer"
            for path, operations in document["paths"].items():
                for method, operation in operations.items():
                    assert "x-payment-info" in operation or "security" in operation, (method, path)
            assert document["paths"]["/v1/info"]["get"]["security"] == []
            # Only what a buyer without an account needs, each with a summary of its own and a tag.
            assert set(document["paths"]) == {
                "/v1/answers", "/v1/answers/{answer_id}", "/v1/benchmarks", "/v1/benchmarks/{benchmark_id}", "/v1/info",
                "/v1/payments/{payment_id}", "/v1/providers", "/v1/receipts/{receipt_id}", "/v1/stats",
            }  # fmt: skip
            assert set(document["paths"]["/v1/benchmarks"]) == {"post"} and set(document["paths"]["/v1/providers"]) == {"get"}
            for path, operations in document["paths"].items():
                for method, operation in operations.items():
                    assert (path, method) in LISTING and operation["tags"] and operation["summary"] == LISTING[path, method][0]
            text = json.dumps(document)
            for name in re.findall(r"#/components/schemas/([A-Za-z0-9_]+)", text):
                assert name in document["components"]["schemas"]
            full = (await plain.get("/openapi-full.json")).json()
            assert full["paths"]["/v1/account"]["get"]["security"] == [{"apiKey": []}]
            assert len(document["components"]["schemas"]) < len(full["components"]["schemas"])

    run(scenario())


def test_a_document_without_a_price_is_kept_only_briefly(monkeypatch: pytest.MonkeyPatch) -> None:
    from fastapi import FastAPI

    from vw_service import discovery

    now, builds, price = [1000.0], [0], {}
    monkeypatch.setattr(discovery.time, "monotonic", lambda: now[0])
    app = FastAPI(title="t", version="1")

    @app.post("/v1/answers")
    def answers() -> None: ...

    def info() -> dict[str, Any]:
        builds[0] += 1
        return {"offers": [], "dynamic": True, **price}

    discovery.install_discovery(app, {"/v1/answers": info}, ["ai"])
    for _ in range(3):  # no quotes yet: one build serves everyone for a few seconds
        app.openapi()
    assert builds[0] == 1
    price["price"] = {"mode": "fixed"}
    now[0] += 6
    assert app.openapi()["paths"]["/v1/answers"]["post"]["x-payment-info"]["price"] and builds[0] == 2
    now[0] += 6
    app.openapi()
    assert builds[0] == 2


def test_an_empty_request_gets_the_402_before_validation_and_a_wrong_one_does_not(shop: Shop) -> None:
    async def scenario() -> None:
        async with shop.plain_client() as plain:
            for sent in ({}, {"json": {}}):
                response = await plain.post("/v1/answers", **sent)  # type: ignore[arg-type]
                assert response.status_code == 402, response.text
                assert response.headers["www-authenticate"].startswith("Payment ") and 'realm="service.test"' in response.headers["www-authenticate"]
                assert int(response.json()["offer"]["amount"]) == shop.world.relayer.worst_case("arith")
            for body in ({"prompt": ""}, {"promt": AGREE}, []):
                assert (await plain.post("/v1/answers", json=body)).status_code == 422
            for raw in (b" ", b"\n{}", b"{"):  # not JSON, or not exactly empty: refused before the limit has run
                assert (await plain.post("/v1/answers", content=raw)).status_code == 422
            # A caller with an API key pays with it: what is wrong with the request is what it needs to hear.
            assert (await plain.post("/v1/answers", json={}, headers={"Authorization": "Bearer x"})).status_code in (401, 422)
            assert (await plain.post("/v1/try", json={})).status_code == 422
        assert shop.jobs() == 0 and shop.gateway.ledger.listing() == []

    run(scenario())


def test_a_payment_for_an_empty_request_is_owed_back_in_full(shop: Shop) -> None:
    """Payment clients pay any 402 by themselves, so the probe's 402 can bring in money for nothing."""
    async def scenario() -> None:
        async with shop.stock_client() as client:
            response = await client.post("/v1/answers", json={})
        assert response.status_code == 422 and response.json()["error"]["code"] == "empty_request"
        payment = response.json()["error"]["payment"]
        assert payment["status"] == "refund_owed" and payment["refund"]["to"] == shop.payer
        assert payment["refund"]["amount"] == payment["amount"] == str(shop.node.balance(OUSD, RECIPIENT))
        assert shop.jobs() == 0

    run(scenario())


def test_mpp_is_off_until_configured_and_refuses_to_start_half_configured(tmp_path: Path) -> None:
    env = {"VW_DB_PATH": str(tmp_path / "x.sqlite3")}
    settings = Settings.from_env(env)
    assert settings.mpp.enabled is False
    assert MppGateway.from_env(settings.mpp, None, lambda: 0, env) is None  # type: ignore[arg-type]
    with pytest.raises(ConfigError, match="VW_MPP_RPC_URL"):
        Settings.from_env(env | {"VW_MPP_RECIPIENT": RECIPIENT})
    with pytest.raises(ConfigError, match="VW_MPP_RECIPIENT"):
        Settings.from_env(env | {"VW_MPP_RECIPIENT": "0x" + "00" * 20, "VW_MPP_RPC_URL": RPC})
    on = Settings.from_env(env | {"VW_MPP_RECIPIENT": RECIPIENT, "VW_MPP_RPC_URL": RPC, "VW_MPP_CHAIN_ID": "42431"})
    assert (on.mpp.chain_id, on.mpp.currency.lower(), on.mpp.challenge_seconds, on.mpp.auto_refund) == (CHAIN, OUSD, 300, False)
    assert (on.mpp.min_refund, on.mpp.refund_daily_cap) == (100, 50_000_000)
    # The margin is gone: a deployment that still sets it is told so instead of being priced differently.
    with pytest.raises(ConfigError, match="VW_MPP_MARGIN_BPS is gone"):
        Settings.from_env(env | {"VW_MPP_RECIPIENT": RECIPIENT, "VW_MPP_RPC_URL": RPC, "VW_MPP_MARGIN_BPS": "1000"})
    assert RPC not in repr(on)  # an RPC URL may carry an API key
    with pytest.raises(ConfigError, match="MPP_SECRET_KEY"):
        MppGateway.from_env(on.mpp, None, lambda: 0, env)  # type: ignore[arg-type]
    with pytest.raises(ConfigError, match="at least 32"):
        MppGateway.from_env(on.mpp, None, lambda: 0, env | {"MPP_SECRET_KEY": "short"})  # type: ignore[arg-type]
    # In market mode the token and the node default to the market's.
    market = Settings.from_env(
        env
        | {
            "VW_MODE": "market", "VW_MARKET_SETTLEMENT_ADDRESS": "0x" + "12" * 20, "VW_MARKET_RPC_URL": "https://node.test",
            "VW_MARKET_TOKEN": "0x" + "34" * 20, "VW_MPP_RECIPIENT": RECIPIENT,
        }
    )
    assert (market.mpp.rpc_url, market.mpp.currency) == ("https://node.test", "0x" + "34" * 20)
