"""A buyer's limits on who may bid (subset.py)."""

from __future__ import annotations

import dataclasses
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient
from market_harness import Market, running_market
from test_market_api import AGREE, SPLIT, api, new_key, specs

from vw_service.app import create_app
from vw_service.market_api import MarketRuntime

SIZE = {"a": "small", "b": "medium", "c": "medium", "mid": "large", "top": "large"}


@pytest.fixture
def world(tmp_path: Path) -> Iterator[Market]:
    with running_market(tmp_path, specs(), task_classes=("arith", "trace")) as market:
        for name, size in SIZE.items():
            assert market.market_store.set_provider(market.providers[name].hex, size=size, name=f"Op {name}")
        market.extra["client"] = TestClient(
            create_app(market.settings, market=MarketRuntime(market.relayer, market.caller), store=market.store)
        )
        yield market


def ask(world: Market, limits: dict[str, Any], prompt: str = AGREE, route: str = "answers") -> tuple[int, dict[str, Any]]:
    _, headers = new_key(world)
    response = api(world).post(f"/v1/{route}", json={"prompt": prompt, "providers": limits}, headers=headers)
    return response.status_code, response.json()


def first_two(world: Market, body: dict[str, Any]) -> set[str]:
    names = {p.hex: n for n, p in world.providers.items()}
    return {names[line["provider"]] for line in body["providers"] if line["role"] == "low_cost"}


@pytest.mark.parametrize("limits", [{"size": ["medium"]}, {"vendors": ["Google", "mistral"]}, {"operators": ["op b", "Op c"]}])
def test_only_the_providers_the_buyer_allows_are_asked(world: Market, limits: dict[str, Any]) -> None:
    for route in ("answers", "try"):
        for _ in range(3):
            status, body = ask(world, limits, route=route)
            assert status == 200 and first_two(world, body) == {"b", "c"}
    assert world.providers["a"].access.calls == 0


def test_the_judges_are_not_narrowed_by_size(world: Market) -> None:
    status, body = ask(world, {"size": ["medium"]}, SPLIT)
    assert status == 200 and body["answer"] == "42" and body["decided_by"] == "mid"


def test_limits_that_leave_no_pair_are_refused_before_anybody_is_asked(world: Market) -> None:
    key_id, headers = new_key(world)
    before = world.store.balance(key_id)
    for limits, code in (
        ({"size": ["small"]}, "too_few_providers"), ({"direct": True}, "too_few_providers"),
        ({"vendors": ["nobody"]}, "too_few_providers"), ({"privacy": "no_retention"}, "too_few_providers"),
    ):  # fmt: skip
        response = api(world).post("/v1/answers", json={"prompt": AGREE, "providers": limits}, headers=headers)
        assert (response.status_code, response.json()["error"]["code"]) == (422, code)
        # Without a key the refusal comes before the request for payment.
        assert api(world).post("/v1/answers", json={"prompt": AGREE, "providers": limits}).status_code == 422
    assert world.store.balance(key_id) == before and all(p.access.calls == 0 for p in world.providers.values())
    assert api(world).post("/v1/answers", json={"prompt": AGREE, "providers": {"sise": ["small"]}}).status_code == 422


def test_a_private_job_reaches_no_provider_that_is_not_private_judges_included(world: Market) -> None:
    label = world.market_store.set_provider
    for name in ("a", "b"):
        label(world.providers[name].hex, privacy="no_retention")
    status, body = ask(world, {"privacy": "no_retention"}, SPLIT)
    assert (status, body["error"]["code"]) == (422, "no_private_judge")
    label(world.providers["top"].hex, privacy="attested")  # more than was asked for
    status, body = ask(world, {"privacy": "no_retention"}, SPLIT)
    assert status == 200 and body["decided_by"] == "trusted" and first_two(world, body) == {"a", "b"}
    assert world.providers["c"].access.calls == 0 and world.providers["mid"].access.calls == 0
    assert ask(world, {"privacy": "attested"})[0] == 422


def test_a_caller_that_signs_its_own_job_sets_the_limits_when_it_asks_for_one(world: Market) -> None:
    client = api(world)
    body = {"prompt": AGREE, "caller": "0x" + "11" * 20, "budget": 10_000_000, "providers": {"size": ["medium"]}}
    named = client.post("/v1/jobs", json=body).json()["authorization"]
    assert {named["provider_a"], named["provider_b"]} == {world.providers["b"].hex, world.providers["c"].hex}
    late = {"prompt": AGREE, "providers": {"direct": True}, "authorization": {"authorization": named, "signature": "0x" + "00" * 65}}
    assert client.post("/v1/answers", json=late).json()["error"]["code"] == "limits_after_signing"


def test_labels_are_the_operators_and_are_lost_with_a_new_registration(world: Market) -> None:
    a = world.providers["a"]
    world.market_store.set_provider(a.hex, privacy="attested")

    def row() -> Any:
        return next(p for p in world.market_store.providers() if p.address == a.hex)

    shown = {p["address"]: (p["size"], p["privacy"]) for p in api(world).get("/v1/providers").json()["providers"]}
    assert shown[a.hex] == ("small", "attested") and shown[world.providers["b"].hex] == ("medium", None)
    world.clock.advance(1)
    unsigned = dataclasses.replace(a.node.registration(a.endpoint), family="other")
    signed = dataclasses.replace(unsigned, signature=a.node.signer.sign_digest(unsigned.digest(world.relayer.domain)))
    assert api(world).post("/v1/providers", json=signed.to_json()).status_code == 201
    assert (row().size, row().privacy) == ("", "")
    for bad in ({"size": "huge"}, {"privacy": "trust me"}):
        with pytest.raises(ValueError):
            world.market_store.set_provider(a.hex, **bad)
