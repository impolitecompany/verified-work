from __future__ import annotations

from dataclasses import dataclass

import pytest

from vw_client.backend import MemoryBackend
from vw_client.canonical import answer_hash, commitment, task_class_id
from vw_client.clock import ManualClock

CLASS = task_class_id("arith")
SPEC = task_class_id("spec")
A, B, C, D = (bytes([n]) * 20 for n in (0xA1, 0xB2, 0xC3, 0xD4))
TRUSTED = bytes([0x77]) * 20
CALLER = bytes([0xCA]) * 20
TREASURY = bytes([0xFE]) * 20
OUTSIDER = bytes([0x99]) * 20
EVALUATOR = bytes([0xE7]) * 20
CHAIN_ID = 31337
SALT_A, SALT_B = bytes([1]) * 32, bytes([2]) * 32
PRICE_A, PRICE_B, PRICE_T = 10_000, 12_000, 100_000
BUDGET = 150_000
FEE_BPS = 250
START_BALANCE = 10_000_000
NO_CAP = 2**256 - 1


def half(price: int, bps: int = FEE_BPS) -> int:
    return price * bps // 20_000


@dataclass
class World:
    backend: MemoryBackend
    clock: ManualClock
    commit_deadline: int
    reveal_deadline: int

    def open(self, budget: int = BUDGET, caps: tuple[int, int, int] = (NO_CAP, NO_CAP, NO_CAP)) -> int:
        return self.backend.open_job(
            CALLER, A, B, TRUSTED, CLASS, SPEC, budget, self.commit_deadline, self.reveal_deadline, *caps
        )

    def commitment(self, job_id: int, provider: bytes, answer: str, salt: bytes) -> bytes:
        return commitment(CHAIN_ID, EVALUATOR, job_id, provider, answer_hash(answer), salt)

    def commit(self, job_id: int, provider: bytes, answer: str, salt: bytes) -> None:
        self.backend.commit(job_id, provider, self.commitment(job_id, provider, answer, salt))

    def reveal(self, job_id: int, provider: bytes, answer: str, salt: bytes) -> None:
        self.backend.reveal(job_id, provider, answer_hash(answer), salt)

    def both(self, job_id: int, answer_a: str, answer_b: str) -> None:
        self.commit(job_id, A, answer_a, SALT_A)
        self.commit(job_id, B, answer_b, SALT_B)
        self.reveal(job_id, A, answer_a, SALT_A)
        self.reveal(job_id, B, answer_b, SALT_B)

    def stats(self, provider: bytes) -> tuple[int, int]:
        record = next(r for r in self.backend.provider_records(CLASS) if r.address == provider)
        return record.jobs, record.passes


def make_world(fee_bps: int = FEE_BPS, prices: tuple[int, int, int] = (PRICE_A, PRICE_B, PRICE_T)) -> World:
    clock = ManualClock(start=1_000)
    backend = MemoryBackend(
        TREASURY, fee_bps, clock, chain_id=CHAIN_ID, evaluator_address=EVALUATOR, trusted_window=500
    )
    backend.mint(CALLER, START_BALANCE)
    for provider, price in zip((A, B, TRUSTED), prices, strict=True):
        backend.set_price(provider, CLASS, price)
    return World(backend, clock, commit_deadline=1_100, reveal_deadline=1_200)


@pytest.fixture
def world() -> World:
    return make_world()
