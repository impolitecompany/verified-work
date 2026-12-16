"""Off-chain client library for the verified work market prototype."""

from .backend import Backend, MemoryBackend
from .canonical import answer_hash, canonical, commitment, keccak256, task_class_id, to_address
from .clock import Clock, ManualClock
from .impolite import Impolite, ServiceError
from .job import JobError, JobResult, ProviderCall, run_job
from .model import Address, BackendError, Job, JobState, Outcome, ProviderRecord
from .provider import OpenAICompatProvider, Provider, ProviderAnswer, ScriptedProvider, extract_answer
from .ranking import NotEnoughProviders, pick_pair, rank, select_pair
from .selection import PairHistory, PairingPolicy, PairRecord, select_pair_by_agreement

__all__ = [
    "Address",
    "Backend",
    "BackendError",
    "Clock",
    "Impolite",
    "Job",
    "JobError",
    "JobResult",
    "JobState",
    "ManualClock",
    "MemoryBackend",
    "NotEnoughProviders",
    "OpenAICompatProvider",
    "Outcome",
    "PairHistory",
    "PairRecord",
    "PairingPolicy",
    "Provider",
    "ProviderAnswer",
    "ProviderCall",
    "ProviderRecord",
    "ScriptedProvider",
    "ServiceError",
    "answer_hash",
    "canonical",
    "commitment",
    "extract_answer",
    "keccak256",
    "pick_pair",
    "rank",
    "run_job",
    "select_pair",
    "select_pair_by_agreement",
    "task_class_id",
    "to_address",
]
