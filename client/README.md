# vw_client

Off-chain client library for the verified work market prototype (see `../SPEC.md` v0.1, sections 1,
2 and 5). It runs one job end to end against a pluggable chain backend and pluggable providers. An
in-memory backend makes everything testable with no network; it is also the executable reference
for the Solidity contract.

## What exists

| Module | Contents |
|---|---|
| `vw_client/canonical.py` | `canonical`, `answer_hash`, `commitment`, `commitment_preimage`, `keccak256`, `task_class_id`, `to_address` (SPEC section 1) |
| `vw_client/ranking.py` | `rank`, `pick_pair`, `select_pair`: pure functions over `ProviderRecord`, injectable `random.Random` (SPEC section 5) |
| `vw_client/selection.py` | `PairHistory`, `PairingPolicy`, `select_pair_by_agreement`: pairing by expected agreement, a proposed replacement for the SPEC section 5 rule |
| `vw_client/selection_eval.py` | measures the pairing rules on the recorded outputs, also `python -m vw_client.selection_eval` |
| `vw_client/model.py` | `JobState`, `Job`, `ProviderRecord`, `Outcome`, `half_fee`, `all_in`, and the `BackendError` exception family |
| `vw_client/backend.py` | `Backend` Protocol, `MemoryBackend` (SPEC section 2) |
| `vw_client/clock.py` | `Clock` Protocol and `ManualClock` (test clock) |
| `vw_client/provider.py` | `Provider` Protocol, `ScriptedProvider`, `OpenAICompatProvider` (stdlib urllib, key passed in by the caller), `extract_answer` (the SPEC `ANSWER:` rule, applied by adapters) |
| `vw_client/job.py` | `run_job(...) -> JobResult` |
| `vw_client/chain.py` | `ChainBackend` (the `Backend` protocol on the Solidity contracts) and `deploy_local`; local Anvil only; needs the `chain` dependencies |
| `vw_client/anvil.py` | `running_anvil()`: a throwaway anvil subprocess on a free loopback port |
| `vw_client/chain_replay.py` | recorded-output replay through the contracts with a gas table, also `python -m vw_client.chain_replay` |
| `vw_client/replay.py` | replay of recorded model outputs, also `python -m vw_client.replay` |
| `vw_client/export.py` | replay as one JSON file for an explorer page, also `python -m vw_client.export out.json` |
| `vectors.json` | canonical, keccak256 and commitment test vectors for the other components |
| `scripts/make_vectors.py` | regenerates `vectors.json` |

## Running

```
uv sync
uv run pytest                           # all tests, no network
uv run pytest -s tests/test_replay.py   # also prints the replay summaries
uv run python -m vw_client.replay [--calls PATH] [--seed N] [--mode ranked|best-pair] [--pool 3|5]
uv run python -m vw_client.export out.json [same options]
uv run python -m vw_client.selection_eval [--seeds 20] [--json out.json]
uv run python scripts/make_vectors.py
(cd ../contracts && forge build)        # artifacts for the chain backend, once
uv run python -m vw_client.chain_replay [--limit 30] [--mode best-pair] [--pool 5] [--seed 0]
uv run --with mypy mypy --strict src && uvx ruff check .
```

`uv sync` installs the `chain` dependency group (web3) by default. The tests in `tests/test_chain.py`
are marked `chain`; they start their own anvil on a free loopback port and skip cleanly when anvil,
web3 or the forge artifacts are missing. `uv run pytest -m "not chain"` leaves them out.

`tests/test_canonical.py` cross-checks `vectors.json` against `~/.foundry/bin/cast` (`cast keccak`,
`cast abi-encode --packed`; local hashing only) and skips that one test when cast is not installed.
The replay tests on real data skip when `real/calls.jsonl` from a checkout of github.com/koko1123/agent-economy (beside this repository, or at `AGENT_ECONOMY_DIR`) or the
task definitions next to it are missing.

## Canonical answers and commitments (SPEC section 1)

- `canonical(answer)`: NFC; every whitespace run (`str.isspace()`, which is what `\s` matches for a
  Python `str` pattern; a test checks every code point) becomes one ASCII space; then the wrapper
  characters `*` `_` `` ` `` `"` `'` and space are stripped from both ends until neither end has
  one. Nothing inside the answer changes, case is preserved, and `.`, `,`, `(`, `$` are not wrappers.
- `extract_answer(text, marker="ANSWER:", require_marker=False)` lives in the provider adapter
  layer. If the output contains the marker it returns the rest of that line after the last marker
  (the marker is case sensitive); otherwise the output is the bare answer. `require_marker=True`
  turns a missing marker into "no answer"; the replay uses it because the recorded prompts asked
  for the marker and an output without one is a truncated chain of thought.
- `commitment(chain_id, evaluator, job_id, provider, answer_hash, salt)` is
  `keccak256(abi.encodePacked(uint256, address, uint256, address, bytes32, bytes32))`, 168 bytes
  packed.
- `vectors.json` commitment entries carry `chainId` (decimal string), `evaluator`, `jobId` (decimal
  string), `provider`, `answer`, `answerHash`, `salt`, `packed`, `commitment`.

## Backend interface

Addresses are 20 raw bytes, hashes and task classes are 32 raw bytes, money is integer 6-decimal
units. `provider`, `caller` and `trusted` arguments stand for `msg.sender`. Every rejected call
raises a subclass of `BackendError` (a revert on chain).

```python
class Backend(Protocol):
    fee_bps: int                 # total fee; jobs snapshot it at open
    treasury: Address
    chain_id: int                # bound into every commitment
    evaluator_address: Address   # bound into every commitment
    def now(self) -> int: ...
    def wait_until(self, timestamp: int) -> None: ...
    def open_job(self, caller, provider_a, provider_b, trusted, task_class, spec_hash, budget,
                 commit_deadline, reveal_deadline,
                 max_price_a, max_price_b, max_price_trusted) -> int: ...
    def commit(self, job_id, provider, commitment) -> None: ...
    def reveal(self, job_id, provider, answer_hash, salt) -> None: ...
    def escalate(self, job_id) -> None: ...
    def submit_trusted(self, job_id, trusted, answer_hash) -> None: ...
    def settle(self, job_id) -> Job: ...
    def get_job(self, job_id) -> Job: ...
    def price_of(self, provider, task_class) -> int: ...
    def provider_records(self, task_class) -> list[ProviderRecord]: ...
    def outcomes(self, job_id) -> list[Outcome]: ...
    def balance_of(self, account) -> int: ...
```

`fee_bps`, `treasury`, `chain_id` and `evaluator_address` are read-only properties in the protocol.
`MemoryBackend(treasury, fee_bps, clock, *, chain_id, evaluator_address, trusted_window=3600)` adds
`mint` (test faucet), `set_price`, `set_fee_bps`, `escrow` and `total_supply`. `LocalBackend` is the
protocol for "a `Backend` with `mint` and `set_price`", which both backends satisfy.

### Rules implemented by MemoryBackend

States are numbered in spec order: Open 0, Committed 1, Revealed 2, Passed 3, Escalated 4,
Resolved 5, Refunded 6. "Before a deadline" means `now < deadline`.

- **fee**: `feeBps` is the total fee, 0..2000, snapshotted into the job at open. For a paid provider
  with price `p`: `half = p * feeBps // 20000`; the caller is charged `p + half`, the provider
  receives `p - half`, the treasury receives `2 * half`. Computed per payment.
- **open**: the three providers are distinct; `now < commitDeadline < revealDeadline`; each provider
  has a positive standing price for the task class; each standing price is `<=` its `max_price_*`
  (`PriceTooHigh` otherwise); the sum of `p + half` over the three providers is `<= budget`
  (`BudgetTooSmall` otherwise); the caller holds `budget`, which moves to escrow. Prices are
  snapshotted into the job. `trustedDeadline = revealDeadline + trusted_window`. Job ids start at 1.
- **commit**: state Open, sender is A or B, `now < commitDeadline`, one non-zero commitment each.
  The second commitment moves the job to Committed. Duplicate commitment bytes are not rejected
  (rejecting them would let one provider block the other by front-running); a copied commitment
  can never be revealed because the hash binds chain id, evaluator, job id and provider address.
- **reveal**: allowed in Committed, or in Open once `now >= commitDeadline` (a lone committer may
  still reveal, but never while the other side could still copy it). `now < revealDeadline`,
  `answerHash` non-zero, and the v0.1 commitment recomputed with the backend's `chain_id` and
  `evaluator_address` equals the sender's commitment. The second reveal moves the job to Revealed.
- **escalate** (anyone): from Revealed when the hashes differ, at any time; from Open or Committed
  only when `now >= revealDeadline`. Equal hashes cannot be escalated.
- **submit_trusted**: only the job's trusted provider, only in Escalated, once, non-zero hash,
  `now < trustedDeadline`.
- **settle** (anyone) is the only call that moves money out of escrow:
  - Revealed with equal hashes -> Passed; A and B are paid.
  - Escalated with a trusted answer -> Resolved; the trusted provider is paid, and so is each cheap
    provider whose revealed hash equals the trusted hash.
  - Escalated with no trusted answer and `now >= trustedDeadline` -> Refunded; nobody is paid.
  - `refund = budget - sum(caller charges)`. Always: `caller charges + refund == budget` and
    `provider receipts + treasury fee == caller charges`.
- **outcome records**, written at settle. `matchedFinal` is true for exactly the providers that
  were paid; `paid` is the standing price or 0; `jobs += 1` per record, `passes += 1` when matched.
  - Passed: one record each for A and B. No record for the trusted provider.
  - Resolved: one record each for A, B (also one that never committed) and the trusted provider.
  - Refunded: a failed record for each cheap provider that did not reveal and for the trusted
    provider that timed out. A cheap provider that did reveal gets no record at all, since nobody
    could judge it.

## Ranking (SPEC section 5)

`cost = price + half` is the caller's all-in charge. `score = passRate * (budget - cost)` with
`passRate = (passes + 1) / (jobs + 2)`, exact `Fraction` arithmetic. Eligible if `cost <= budget`
and `score > 0`. Top 3 by score, equal scores ordered at random by the injected rng; then 2 of the
3 uniformly at random.

## Pairing by expected agreement (`selection.py`)

The SPEC section 5 rule pairs two of the top three providers at random, so the third-best provider is
in two of every three jobs and nothing ever narrows the choice to the pair that agrees. With a
`PairHistory`, `run_job` uses `select_pair_by_agreement` instead. The rule, for one job in one task
class (exact `Fraction` arithmetic, defaults in `PairingPolicy`):

1. Candidates: every pair of eligible providers (eligibility as in SPEC section 5) whose two all-in
   costs plus the trusted provider's all-in cost fit the budget.
2. Minimum evidence (`min_jobs = 3`): if a provider in some candidate pair has fewer than 3 jobs in
   the class, take the candidate pair whose (fewer jobs, more jobs) is smallest.
3. Exploration (`explore_bps = 500`): otherwise, with probability 5%, take a candidate pair uniformly
   at random.
4. Exploitation: otherwise take the pair with the lowest expected charge
   `p * (cA + cB) + (1 - p) * (cT + max(cA, cB))`, where `c` are all-in costs and
   `p = (agreed + W * passRate(A) * passRate(B)) / (jobs + W)` with `W = 8` (`prior_weight`). `jobs`
   and `agreed` are the pair's settled jobs together in the class and how many of them passed by
   agreement; `passRate` is the SPEC `(passes + 1) / (jobs + 2)`.

Ties in 2 and 4 are broken uniformly at random. Everything the rule reads is public: outcome records,
and for each job its two providers and whether it passed by agreement. `PairHistory` holds the pair
counts; `run_job` adds each settled job to the one it is given, and one can be rebuilt from
`PairRecord`s. `ChainBackend` has no reader for pair history yet.

What it does not solve: two colluding providers that always return the same answer have a perfect
agreement record and will be chosen. The v0.1 rule has the same weakness through the pass rate. The
defence is still the bond and the sampled audit (SPEC section 4), not the pairing rule. Exploration
keeps every pair in use at a known minimum rate, which is what gives the audit something to compare.

### Measured (synthetic tasks, n = 180, 20 seeds)

`python -m vw_client.selection_eval`: real `run_job` calls on `MemoryBackend` over the recorded
answers of the five low-cost models, one task class per task type (60 tasks each), model cost from the
recorded `usd` of each call a job made. Mean, with the standard deviation across seeds in brackets.

| Setting | Model cost per job (USD) | Passed by agreement | Final answer correct |
|---|---|---|---|
| Trusted model alone | 0.00538 | n/a | 97.2% |
| v0.1 rule, pool of three, one class (the old default) | 0.00438 (0.00016) | 31.6% | 97.8% |
| v0.1 rule, pool of five, class per type | 0.00371 (0.00034) | 55.9% | 98.1% |
| Agreement rule, cold start, all 180 jobs | 0.00314 (0.00041) | 64.6% | 98.2% |
| Agreement rule, first / middle / last 60 jobs | 0.00383 / 0.00299 / 0.00259 | 51.6% / 69.6% / 72.8% | 98.2% / 98.2% / 98.3% |
| Agreement rule, learned online on 90 tasks, frozen, measured on the other 90 | 0.00269 (0.00051) | 72.7% | 98.3% |
| Agreement rule, every pair run on the 90 training tasks, frozen, other 90 | 0.00231 (0.00025) | 77.3% | 98.3% |
| v0.1 rule, learned online on 90 tasks, frozen, other 90 | 0.00356 (0.00029) | 58.3% | 98.4% |
| Best pair per type chosen with hindsight, all 180 | 0.00236 | 76.7% | 98.3% |
| Best single low-cost model alone (`openai-gpt-oss-120b`, chosen with hindsight) | 0.00026 | n/a | 83.9% |

Reading it honestly:

- From a cold start the rule costs 0.00314 USD per job over its first 180 jobs: 42% less than the
  trusted model alone and 28% less than the old default, but a third more than the hindsight pairing
  (0.00236). The gap is the cost of learning: with 60 tasks per type, a large part of the run is spent
  finding out which pair agrees.
- After 90 jobs of its own history the frozen rule costs 0.00269 on unseen tasks, still about 15% above
  hindsight, and it varies a lot between splits (sd 0.00051). Thirty jobs per class, spread over ten
  possible pairs, is not enough to tell the best pair from the second best reliably; on the `string`
  tasks the best pair agrees 63% of the time and the next 47%.
- Given full information on the training half (every pair on every task, ten times the jobs a market
  would pay for) the rule picks the hindsight pairs in all 20 splits. So the rule is not what limits
  it; the amount of evidence is.
- Accuracy does not depend on the pairing rule to within noise (98.1% to 98.3%); the rule changes cost.
- `explore_bps`, `min_jobs` and `prior_weight` were set to round values after trying a handful of
  alternatives on these same 180 tasks. Alternatives differed by less than the seed-to-seed spread,
  but the defaults have not been validated on other data. In a side experiment, dropping the pair history and using only
  the product of pass rates did as well or slightly better on this run length; the pair term is there for
  providers whose errors are correlated, which this data is too small to show.
- These are synthetic tasks. No real workload has been tested.

## run_job

`run_job(backend, caller, task_prompt, task_class, budget, providers_by_address, trusted_address, rng,
*, commit_window=300, reveal_window=300, history=None, policy=None, reputation=None, record=True)
-> JobResult`

Without `history` the pair comes from the SPEC section 5 rule, exactly as before. With a `PairHistory`
it comes from `select_pair_by_agreement` under `policy` (default `PairingPolicy()`), and the settled
job is added to the history. `reputation` (provider -> `(jobs, passes)`) replaces the backend's own
records for selection, and `record=False` leaves the history untouched: a caller that curates its own
statistics, as the service does, selects from them read-only and decides separately what may add to them.

1. Ranks the backend's provider records for the task class with `backend.fee_bps`, restricted to
   addresses the caller has a `Provider` for and excluding the trusted provider.
2. Picks the pair uniformly among the pairs of the top 3 whose all-in costs plus the trusted
   provider's all-in cost fit the budget. Raises `NotEnoughProviders` (nothing is opened) if none.
3. Opens the job with `specHash = keccak256(utf8(task_prompt))` and, as price protection, the three
   prices it ranked with as the maxima.
4. Each cheap provider solves and commits (commitments use `backend.chain_id` and
   `backend.evaluator_address`); then each reveals. A provider that raises or returns an empty
   canonical answer never commits, which the contract sees as a missing reveal.
5. On agreement it settles (Passed) without asking the trusted provider. Otherwise it waits for the
   reveal deadline if a reveal is missing, escalates, asks the trusted provider, and settles
   (Resolved). If the trusted provider also fails, it waits for the trusted deadline and settles
   (Refunded, `answer is None`).

`JobResult` carries `charges` (caller side, per provider), `payments` (provider side), `fee`,
`refund`, `escalated`, `agreed`, the pair and the final canonical answer and hash, and `calls`: one
`ProviderCall(provider, role, answer, cost_nano, error)` per provider asked, in order. A provider that
raises is still treated as a missing answer, but its exception is kept in `error`. A provider may
return `ProviderAnswer(text, cost_nano)` instead of a string to report what the call cost (nano-dollars).
Pass `random.SystemRandom()` as `rng` outside tests: it drives both the pairing and the salts.

## Replay and export

Prices (cheap 10000, trusted 100000), budget (150000) and fee (250 bps) are replay constants.
`modelCostUsd` figures come from the `usd` field of the recorded solve calls.

- `--mode ranked` (default, pool 3): one task class, SPEC ranking, random pair of the top 3.
  `--pool 5` adds `deepseek-v4-flash` and `mistral-small-3-2-24b-instruct`.
- `--mode best-pair` (pool 5): one task class per task type; always pairs the two cheap models that
  agree most often with the trusted model on that type (chosen in-sample, so this is an upper
  bound for that policy, not a forecast). Needs `agent_economy.real.tasks` from the repo that holds
  the calls file; it is imported read-only with bytecode writing off, and the mode is skipped with
  a message when it is not importable. When task definitions are available both modes also grade
  the final answer against the ground truth.
- `load_task_records(repo, count)` returns type, prompt text and ground-truth answer per task;
  `load_tasks` (type and answer only) is kept for existing callers.
- There is no separate "lenient" mode any more: v0.1 `canonical` strips everything it stripped.
- `python -m vw_client.export out.json` writes `schema`, `config`, `providers` (jobs, passes,
  pass rate, price, earned, per-class records), `jobs` (id, task class, pair, agreed or escalated,
  final answer hash, charges, receipts, fee, refund, model cost) and `totals`.

## Chain backend (local Anvil only)

`ChainBackend(w3, evaluator_address, *, keeper)` implements `Backend` on `AgreementEvaluator` and the
vendored ERC-8183 escrow, with ABIs and bytecode loaded from `../contracts/out`. `run_job` runs
against it unchanged. `deploy_local(w3, *, admin, treasury, fee_bps, trusted_window=3600,
settle_window=3600, prices=None, balances=None)` deploys MockUSDC and the two UUPS contracts, each
behind its own `ERC1967Proxy`: the escrow implementation initialised with `initialize(treasury,
admin)`, and the `AgreementEvaluator` implementation (no constructor arguments) initialised with
`initialize(escrow, token, reputationSink, owner, treasury, feeBps, trustedWindow, settleWindow)`.
The evaluator is the proxy address with the implementation ABI everywhere (hook whitelist,
commitments, `ChainBackend`). It then allowlists the token, leaves the escrow fees at zero (all as
in the forge test `setUp`), sets prices, mints balances, and returns a `ChainBackend`.

Existing deployments: `load_deployment(chain_id)` reads `../contracts/deployments/<chainId>.json`
into a `Deployment` (proxy and implementation addresses, token, seat, owner, treasury, fee and
windows). It is a pure file read for any chain id and contacts no node. A file with
`"broadcast": false` comes from a simulated run, so its addresses hold no code.
`ChainBackend.attach(w3, *, keeper)` loads the file for the node's chain id, checks that the
evaluator address holds code and that the escrow, token and seat it reports match the file, and
returns a backend without sending anything. Like the constructor it only accepts chain id 31337.

Safety properties of the prototype:

- Every transaction and every time-travel call first checks that the node's chain id is 31337 and
  raises `NotLocalChain` otherwise. The constructor and `deploy_local` check too.
- Senders are the node's own unlocked dev accounts through `eth_sendTransaction`. The module handles
  no private keys, reads no environment variables and no files other than the forge artifacts.
- `running_anvil` binds 127.0.0.1 on a free port and never passes a fork URL.

How the protocol maps:

| Backend call | On chain |
|---|---|
| `open_job` | `escrow.createJob(seat, evaluator, expiredAt, "", evaluator, 0)`, `evaluator.openJob(jobId, params)`, `token.approve(escrow, budget)`, `escrow.fund(jobId, token, budget, "")`, all from the caller; `expiredAt = revealDeadline + trustedWindow + settleWindow`; the job id is the escrow's |
| `commit`, `reveal`, `submit_trusted` | the same-named evaluator calls from the provider |
| `escalate` | no transaction; checks that the contract already reports Escalated |
| `settle` | `evaluator.finalize(jobId)` from the keeper |
| `get_job` | `getJob` plus the time-adjusted `stateOf`; settlement amounts from the `Outcome` and `Finalized` events and the snapshotted prices and fee |
| `provider_records` | providers from `PriceSet` events with a non-zero `priceOf`; `jobs` = number of `Outcome` events, `passes` = those with `matchedFinal` |
| `now` / `wait_until` | latest block timestamp / `evm_setNextBlockTimestamp` + `evm_mine` |

Reverts become the reference exceptions: `WrongState`, `NotCommitted` -> `InvalidState`;
`Unauthorized` -> `NotParticipant`; `DuplicateParty`, `BadDeadlines`, `ZeroAddress`,
`EmptyCommitment`, `ExpiryTooEarly`, `FeeTooHigh` -> `InvalidParams`; `NoPrice` -> `PriceNotSet`;
`PriceAboveMax` -> `PriceTooHigh`; `BudgetTooSmall`, `DeadlinePassed` -> same name;
`CommitmentMismatch` -> `BadReveal`; `RevealNotOpen`, `TrustedWindowOpen` -> `TooEarly`;
`AlreadyDone` -> `AlreadyCommitted` or `AlreadyRevealed` by call; `ERC20InsufficientBalance` ->
`InsufficientBalance`. Anything else is a `ChainError`.

### Contract versus reference: differences found

The differential test drives 32 seeded scenarios (prices, fee 0..2000 bps, budget slack, each cheap
provider answering x, y, committing without revealing or not at all, trusted answering x, y, z or
timing out) through both backends with the same code. Token balance changes of caller, both cheap
providers, trusted provider and treasury are identical in all 32, as are the end state, final hash,
charges, receipts, fee, refund and the per-provider outcome records, with no exceptions. The
remaining differences below are each pinned by a `test_discrepancy_*` test in `tests/test_chain.py`
(9 and 10 are documented only).

1. Resolved. On a Refunded job a cheap provider that revealed gets no outcome record on either side
   (it could not be judged); one that did not reveal, and the trusted provider that timed out, get
   a failed record on both. Pinned by `test_refunded_job_leaves_no_record_for_a_provider_that_revealed`.
2. **ERC-8183 expiry.** `finalize` after `revealDeadline + trustedWindow + settleWindow` pays nobody
   and refunds the caller, even when both reveals matched or the trusted provider answered; the
   outcome is then `paid=false, matchedFinal=true`. The reference has no expiry and still pays, as
   SPEC section 2 describes. The contract deviates from the SPEC here (forced by the escrow).
3. **The caller may not be one of the three providers** on chain (`DuplicateParty`). The reference
   allows it. SPEC.md is silent.
4. **Open is not atomic on chain.** If `openJob` reverts (price above maximum, budget too small,
   no price) the `createJob` before it has already succeeded and leaves an unfunded ERC-8183 job,
   so job ids skip. A caller short of tokens would only fail at `fund`, the fourth transaction;
   `ChainBackend.open_job` checks the balance first to avoid that.
5. **Escalation is implicit on chain.** There is no escalate transaction: two different reveals
   store Escalated at once (the reference stays Revealed until `escalate`), and a missing reveal
   escalates by time inside `submitTrusted` and `finalize`. The reference rejects `submit_trusted`
   and `settle` until `escalate` was called. Same money and end states.
6. Resolved. A zero `answerHash` is rejected on both sides in `reveal` and in the trusted submission
   (`EmptyAnswerHash` on chain, `InvalidParams` in the client). Pinned by
   `test_zero_answer_hash_is_rejected`.
7. **Unknown job.** The contract answers `WrongState` (or `Unauthorized` in `submitTrusted`) because
   it cannot tell an unknown job from one in the wrong state; the reference raises `UnknownJob`.
8. **Price 0** withdraws an offer on chain (`setPrice(class, 0)`); the reference rejects a
   non-positive price.
9. **Time.** A transaction is mined in a block after the one `now()` reports, so the last second
   before a deadline that the reference accepts is already too late on chain.
10. `Outcome.paid` is a bool on chain and an amount in the reference; `ChainBackend.outcomes`
    converts it with the snapshotted price.

### Gas per job

`python -m vw_client.chain_replay --limit 30` (best-pair mode, pool 5, seed 0, fee 250 bps, Anvil
defaults, contracts built with the optimizer at 200 runs, both contracts behind ERC1967 proxies).
30 jobs: 25 agreed, 5 resolved by the trusted provider.

| Step | Sender | Agreed job, mean gas | Escalated job, mean gas |
|---|---|---|---|
| createJob | caller | 156,571 | 155,887 |
| openJob | caller | 430,546 | 430,549 |
| approve | caller | 46,330 | 46,330 |
| fund | caller | 104,832 | 104,832 |
| open sequence, total | caller | 738,279 | 737,598 |
| commits (both) | cheap providers | 120,850 | 96,073 |
| reveals (both) | cheap providers | 153,821 | 126,140 |
| trusted submit | trusted provider | 0 | 61,806 |
| finalize | anyone | 320,585 | 329,765 |
| total | | 1,333,535 | 1,351,382 |

Mean over all 30 jobs: 1,336,509 gas (min 1,265,700, max 1,416,739), 5.5% more than the 1,266,900
measured before the evaluator moved behind a proxy. One commit is about 60,400 gas (57,837 for a
lone committer) and one reveal about 76,900. The caller carries 55% of the gas, and `openJob` alone
is about a third of the job. Cost in dollars is `gas * gas price * ETH price`; this measures
execution gas only, not an L2's data fee.

## The provider market (settlement through `WorkSettlement`)

Installed with the extras `market` (signing, the provider protocol and server, the caller SDK) and `mpp`
(buying answers from MPP directory services). The service's README describes the market as a whole
(`../service/README.md`, "Market mode"); the pieces that live here:

| Module | What it is |
|---|---|
| `settlement.py` | The contract's message formats and nothing else: domain, type hashes, job key, commitment, digests, fee, signature checks, `ASSUMPTIONS`. Domain version 3: 18-field `JobAuthorization` with `midProvider`, `maxPriceMid` and `maxFlatFee`, `MidAnswer`, outcome `MidDecided`, reasons 20 to 26, the flat fee in `expected_event` and `budget_for`. Checked against all four jobs of `../settlement/vectors.json` (decided by the mid provider, escalated past it, no mid provider, agreed with a flat fee) |
| `settlement_backend.py` | `SettlementBackend`; `MemorySettlement`, a mirror of the contract's `_settleOne`; `ChainSettlement`, which works only on chains 31337 and 42431 and only calls `eth_call` and `eth_estimateGas`, returning unsigned transactions for an operator (`pullAndSettleBatch`, `pull`, `postTrustedAnswer`). It has no method that signs or sends; the only code that does is the service's testnet runner |
| `provider_protocol.py` | The provider protocol `vw-provider/2` (low-cost, mid and trusted roles; `prepare` before a job exists, and a commit that is declined when there is no answer): its specification, messages and the client a relayer uses |
| `provider_server.py` | The reference provider: `ProviderNode` and its HTTP app; model access is pluggable (`RecordedAccess`, `OpenAICompatibleAccess`, `mpp_access.MppAccess`) |
| `provider_cli.py` | `python -m vw_client.provider_cli check|serve|register --config provider.json` |
| `bids.py` | A provider's standing bid per task class: rolling upstream cost and pass rate, a margin, and a floor at expected cost |
| `mpp_access.py` | Buys one model answer over MPP with pympp. Refuses to start without a daily cap, a per-call maximum and a session deposit cap; intent `charge` (default) or `session` per upstream service |
| `mpp_directory.py` | The cached directory listing, its refresh, unpaid 402 quotes, and the pricing table. Cannot pay |
| `caller.py` | The caller SDK: typed data to sign, a check of what a relayer proposes, and verification of the `JobSettled` event. Opens nothing on-chain |

What pympp provides and what was built on it: pympp does the 402 exchange (`PaymentTransport`), challenge
and credential encoding, receipts, and the Tempo `charge` and `session` client methods including signing.
Built here: the single spending gate (pympp's `max_payment` only covers charges, so the gate is the
`order_challenges` hook: intent, currency, chain and all three limits are checked there and the amount is
reserved before pympp may pay), the daily ledger, recording each payment's amount and receipt reference,
keeping an origin allowlist so a redirect is never paid, and treating every payment whose credential was sent
as spent whatever the service answers, a 402 included (the service holds a signed payment and its word that it
did not take it is not proof; the ledger has no way to give a reservation back), and a breaker per upstream
service: after three payments in a row with nothing usable delivered (a refusal, an error, an answer without
text) no payment goes to that service for an hour; then exactly one trial payment is let through, whoever
else asks meanwhile is refused, and only a delivered answer closes the breaker. Not tested against a real service: every MPP test uses a mocked one.

**Watcher duty.** Signatures carry no time, so the contract honours only what reached the chain: a reveal
must be on record before the reveal deadline, a mid or a trusted answer before `revealDeadline + trustedWindow`, or
the provider can be settled around and not paid. `ProviderNode.watch()` finds every job the node revealed or
answered that is not settled five minutes before that deadline (`watch_margin_seconds`; when the job left
less time, halfway between the reveal and the deadline) and builds the `postReveal`, `postMidAnswer` or
`postTrustedAnswer` transaction for it: `postReveal` with the node's own signed commit and reveal and the
counterparty's signed commit, to be sent by the provider's own account; `postMidAnswer` (the job's mid
provider) and `postTrustedAnswer`, which anyone may send. The node holds
no way to send it. `provider_cli serve` runs the watcher every 15 seconds (`watch_interval_seconds`), simulates
the call against the configured node, prints the alert between two lines of exclamation marks on stderr,
logs it at CRITICAL (`vw_client.provider`), and serves all alerts at `GET /v1/alerts` to the holder of the
access token. An operator, or a script with the provider's key, must send it. Whether a job is settled is read
from the chain; when the chain cannot be read the job counts as unsettled and the alert is raised.
`MemorySettlement` mirrors the rules these calls rely on (reasons 17 to 19, `post_reveal`,
`post_trusted_answer`, `posted_evidence`, `clear_evidence`).

`run_job` gained the ladder (`middle_address`) and the family rule (`families`); without them it behaves as
before, and the on-chain backends keep using two rungs. `python -m vw_client.selection_eval` reports both.

## Not done

- `ChainBackend` works on a local Anvil node only, by construction (chain id 31337, unlocked node
  accounts, Anvil time travel). There is no signing, no nonce or fee management, no retry, no
  reorg handling and no log indexing beyond `get_logs` from block 0.
- No x402 payments and no real token: MockUSDC on Anvil, or the ledger inside `MemoryBackend`.
- No prompt encryption. Prompts go to providers in the clear and only `specHash` reaches the backend.
- No batched lane (SPEC section 3) and no audit sampling (SPEC section 4).
- `OpenAICompatProvider` is only exercised against a mocked HTTP call. No retries, no streaming.
- Providers are called one after the other in one process; there is no concurrency and no
  wall-clock timeout on a provider.
- Answers are compared exactly after SPEC canonicalisation. `6997.` and `6997`, `1,000` and `1000`,
  or `Paris` and `paris` are different answers.
