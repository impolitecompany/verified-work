from __future__ import annotations

import atexit
import os
import random
import uuid
from collections.abc import Callable
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from vw_service.app import create_app
from vw_service.config import Settings
from vw_service.providers import Example, ModelAnswer, Providers, Task
from vw_service.store import Store


def database_url_for_test() -> str:
    """A fresh database on the Postgres server named by VW_TEST_POSTGRES_URL (the server test_backends.py
    uses), dropped when the test run ends; "" when it is not set, and the caller uses a SQLite file."""
    server = os.environ.get("VW_TEST_POSTGRES_URL", "").strip()
    if not server:
        return ""
    import psycopg
    from psycopg.conninfo import conninfo_to_dict, make_conninfo

    name = "vwtest_" + uuid.uuid4().hex[:16]
    with psycopg.connect(server, autocommit=True) as admin:
        admin.execute(f'CREATE DATABASE "{name}"')

    def drop() -> None:
        with psycopg.connect(make_conninfo(server), autocommit=True) as admin:
            admin.execute(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)')

    atexit.register(drop)
    return "postgresql://{user}:{password}@{host}:{port}/{dbname}".format(**(conninfo_to_dict(server) | {"dbname": name}))


LOW_A, LOW_B, TRUSTED = "low-a", "low-b", "trusted"
LOW_COST_NANO, TRUSTED_COST_NANO = 100_000, 5_000_000  # 0.0001 and 0.005 USD per call
# Placeholder pricing defaults: low-cost 10000, trusted 100000, fee 200 bps -> half fees 100 and 1000.
LOW_ALL_IN, TRUSTED_ALL_IN = 10_100, 101_000
REQUIRED_BUDGET = 2 * LOW_ALL_IN + TRUSTED_ALL_IN


@dataclass
class FakeProviders:
    """Scripted answers per model and prompt. Records every call so tests can assert none was made."""

    answers: dict[str, dict[str, str]] = field(default_factory=dict)
    calls: list[tuple[str, str]] = field(default_factory=list)
    mode: str = "fake"
    low_cost_models: tuple[str, ...] = (LOW_A, LOW_B)
    trusted_model: str = TRUSTED
    metered: bool = False  # True makes it behave like live providers for billing

    def script(self, prompt: str, low_a: str, low_b: str, trusted: str = "") -> None:
        for model, answer in ((LOW_A, low_a), (LOW_B, low_b), (TRUSTED, trusted)):
            self.answers.setdefault(model, {})[prompt] = answer

    def prepare(self, prompt: str, account: str | None = None) -> Task:
        return Task(prompt=prompt, account=account)

    def worst_case_nano(self, model: str, prompt: str) -> int:
        if not self.metered:
            return 0
        return 2 * (TRUSTED_COST_NANO if model == TRUSTED else LOW_COST_NANO)

    def answer(self, model: str, task: Task) -> ModelAnswer:
        self.calls.append((model, task.prompt))
        cost = TRUSTED_COST_NANO if model == TRUSTED else LOW_COST_NANO
        task.spent_nano += cost
        return ModelAnswer(self.answers.get(model, {}).get(task.prompt, ""), cost)

    def known_cost_nano(self, model: str, task: Task) -> int | None:
        return TRUSTED_COST_NANO if model == TRUSTED else LOW_COST_NANO

    def examples(self, limit: int, offset: int) -> list[Example]:
        return []


@dataclass
class Service:
    client: TestClient
    store: Store
    settings: Settings
    providers: Any

    def new_key(self, usd_micro: int = 0, label: str = "test") -> tuple[int, str, dict[str, str]]:
        key_id, raw_key = self.store.create_key(label)
        if usd_micro:
            self.store.credit(key_id, usd_micro, "test")
        return key_id, raw_key, {"Authorization": f"Bearer {raw_key}"}


MakeService = Callable[..., Service]


@pytest.fixture
def make_service(tmp_path: Path) -> MakeService:
    def build(providers: Providers | None = None, seed: int = 0, **overrides: Any) -> Service:
        settings = replace(Settings(db_path=str(tmp_path / "service.sqlite3")), **overrides)
        providers = providers if providers is not None else FakeProviders()
        app = create_app(settings, providers=providers, rng=random.Random(seed))
        return Service(TestClient(app), app.state.store, settings, providers)

    return build


@pytest.fixture
def service(make_service: MakeService) -> Service:
    return make_service()
