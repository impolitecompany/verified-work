"""Off-chain client library for the verified work market prototype."""

from .backend import Backend, MemoryBackend
from .canonical import answer_hash, canonical, commitment, keccak256, task_class_id, to_address
from .clock import Clock, ManualClock
from .job import JobError, JobResult, run_job
from .model import Address, BackendError, Job, JobState, Outcome, ProviderRecord
from .provider import OpenAICompatProvider, Provider, ScriptedProvider, extract_answer
from .ranking import NotEnoughProviders, pick_pair, rank, select_pair

__all__ = [
    "Address",
    "Backend",
    "BackendError",
    "Clock",
    "Job",
    "JobError",
    "JobResult",
    "JobState",
    "ManualClock",
    "MemoryBackend",
    "NotEnoughProviders",
    "OpenAICompatProvider",
    "Outcome",
    "Provider",
    "ProviderRecord",
    "ScriptedProvider",
    "answer_hash",
    "canonical",
    "commitment",
    "extract_answer",
    "keccak256",
    "pick_pair",
    "rank",
    "run_job",
    "select_pair",
    "task_class_id",
    "to_address",
]
