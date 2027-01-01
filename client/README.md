# vw_client

Off-chain client library for the verified work market. Two parts live here.

- **The market code** (`settlement.py`, `settlement_backend.py`, `caller.py`, `provider_protocol.py`,
  `provider_server.py`, `provider_cli.py`, `bids.py`, `mpp_access.py`, `mpp_directory.py`): the message formats
  of the `WorkSettlement` contract in `../contracts`, an in-memory mirror of it, the caller SDK and the
  reference provider. See "The provider market" below. This is what `../service` runs on.
- **The reference job model** (`backend.py`, `job.py`, `model.py`, `ranking.py`, `selection.py`, `replay.py`,
  `export.py`, `selection_eval.py`): one job end to end against the in-memory `MemoryBackend`, which models
  the retired escrow design of `../SPEC.md` (v0.1, sections 1, 2 and 5). It is kept because pair selection,
  the recorded-output replays and the measurements in `../service` are built on it. The on-chain backend
  for that design (`chain.py`, `anvil.py`, `chain_replay.py`) and its contracts were removed; they are in
  git history up to commit 34dc9b4.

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
uv run mypy --strict src && uv run ruff check .
```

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
protocol for "a `Backend` with `mint` and `set_price`", which `MemoryBackend` satisfies.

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
   the class, take the candidate pair with the fewest jobs, and of those one at random whose
   expected charge is within 5% of the lowest: finding out about a provider is no reason to overpay for
   it, and jobs that leave no record must not all go to the one cheapest pair.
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
`PairRecord`s.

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

## Run a provider

You answer jobs with your own model and are paid in USDC.e on Tempo each time your answer equals the final
one. You need a model behind an OpenAI-compatible endpoint (Ollama and vLLM both work), a public https
address that leads to your machine, and [uv](https://docs.astral.sh/uv/). Your model's licence or API terms
must let you sell its answers.

```
uv tool install --python 3.13 "vw-client[market,mpp] @ https://github.com/impolitecompany/verified-work/archive/refs/heads/main.zip#subdirectory=client"

vw-provider init --name "Your Company" --model qwen2.5:3b --family qwen --base-url http://127.0.0.1:11434/v1 \
                 --price-usd 0.0005 --public-endpoint https://provider.example.com
vw-provider probe       # five questions with known answers: is the model right, and fast enough?
vw-provider serve       # leave this running
vw-provider register    # in a second terminal: checks the public address, then registers
```

Then email agentk@impolitecompany.io with the provider's address, the exact model and the output of `probe`.
A person reads it and checks that the endpoint answers. Until you are approved you get no jobs, and approval
can be withdrawn. Name the model's real vendor: two models of one vendor are never paired.

```
vw-provider earnings
vw-provider withdraw --to 0x...          # shows what it would do; add --yes to send it
```

- **Files.** `init` writes `provider.json`, which holds no secret, and `provider-secrets.json`, which holds the
  signing key. That key owns everything the provider earns: back it up, and share it with nobody.
- **Name.** The market's public list shows `--name`, `--model` and `--family` once you are approved. A changed name or
  model has to be registered and approved again.
- **Public address.** `serve` listens on 127.0.0.1:8101; a reverse proxy or a tunnel with a fixed name brings
  https to it. In a container, set `listen.host` to `0.0.0.0`. A changed address, model family or list of
  task classes has to be registered and approved again. A plain restart does not.
- **Price.** `--price-usd` is the least you accept for a paid answer, and you receive it less 1%, your half of
  the contract's fee. If your model costs you money per token, add `--usd-per-mtok-in` and
  `--usd-per-mtok-out`: the bid then also covers the answers you are not paid for. Name the variable that
  holds the endpoint's API key with `--api-key-env`.
- **Unpaid work.** You are asked for an answer before a job names you, and are paid only if you are picked and
  your answer matches. `"limits_per_caller": {"prepares_per_hour": 600, "prepares_per_caller_per_hour": 60}`
  in `provider.json` are the default limits on that. Everything bought through the hosted API comes from one
  caller, so the second number is the one that counts.
- **Speed.** The free demo asks every low-cost provider at once and goes on with the first two answers that make
  a pair. Aim for under five seconds.
- **Withdrawing.** Earnings are credit in the contract until you withdraw them. The network fee is paid in
  USDC.e from the provider's own wallet, about $0.001, so send it that much before the first withdrawal.
- **Alerts.** `UNSETTLED JOB` on the terminal means that a job you answered is not settled shortly before its
  deadline. The alert has the transaction that puts your answer on record.

## The provider market (settlement through `WorkSettlement`)

Installed with the extras `market` (signing, the provider protocol and server, the caller SDK), `mpp`
(buying answers from MPP directory services) and `kms` (boto3, for keys held in AWS KMS). The service's README describes the market as a whole
(`../service/README.md`, "Market mode"); the pieces that live here:

| Module | What it is |
|---|---|
| `settlement.py` | The contract's message formats and nothing else: domain, type hashes, job key, commitment, digests, fee, signature checks, `ASSUMPTIONS`. Domain version 3: 18-field `JobAuthorization` with `midProvider`, `maxPriceMid` and `maxFlatFee`, `MidAnswer`, outcome `MidDecided`, reasons 20 to 26, the flat fee in `expected_event` and `budget_for`. Checked against all four jobs of `../contracts/vectors.json` (decided by the mid provider, escalated past it, no mid provider, agreed with a flat fee) |
| `signers.py` | Who signs. `Signer` is the one interface every signing site takes: `address`, `sign_digest` (the EIP-712 messages) and `sign_transaction` (an EIP-1559 dict or a `pytempo.TempoTransaction`). `LocalSigner` holds a key in the process (tests, local trials, testnet keystores). `KmsSigner` uses a key in AWS KMS (key spec `ECC_SECG_P256K1`, `kms:Sign` with `MessageType=DIGEST`, `kms:GetPublicKey`): the address is derived from the DER public key, the DER signature is parsed, `s` is put in the low half of the curve order, and `v` is found by recovering with both parities against the known address; a reply that recovers to another address is refused. boto3 is created with no credentials passed, so they come from the AWS default chain (on ECS the task role). Tested against a fake KMS client only (`tests/test_signers.py`), never against AWS |
| `settlement_backend.py` | `SettlementBackend`; `MemorySettlement`, a mirror of the contract's `_settleOne`; `ChainSettlement`, which by default works only on chains 31337 and 42431 (mainnet, 4217, only when whoever constructs it names it in `allowed_chain_ids`; the provider CLI does so on `"allow_mainnet": true` in its config) and only calls `eth_call` and `eth_estimateGas`, returning unsigned transactions for an operator (`pullAndSettleBatch`, `pull`, `postTrustedAnswer`). It has no method that signs or sends; the only code that does is the service's testnet runner |
| `provider_protocol.py` | The provider protocol `vw-provider/2` (low-cost, mid and trusted roles; `prepare` before a job exists, and a commit that is declined when there is no answer): its specification, messages and the client a relayer uses |
| `provider_server.py` | The reference provider: `ProviderNode` and its HTTP app; model access is pluggable (`RecordedAccess`, `OpenAICompatibleAccess`, `mpp_access.MppAccess`) |
| `provider_cli.py` | Installed as `vw-provider`: `init`, `probe`, `check`, `serve`, `register`, `earnings`, `withdraw`; the first two and the last two are in `provider_setup.py`, and `withdraw --yes` is the only command that sends a transaction. The provider's signing key is a local key (`"key_env"`: the name of a variable) or a KMS key (`"kms_key"`: id, alias or ARN), never both. The payer key of its upstream MPP payments (`"payer_key_env"`) can only be local: pympp 0.32 signs Tempo transactions from the raw key (`TempoAccount.private_key`) and offers no signer hook, so keep that account's balance small |
| `provider_runner.py`, `provider_lineup.py` | Several providers in one container, and the config generator for them (below) |
| `chat.py` | Chat turns: one reply of a model to a conversation, tool calls included, which a provider may sell to a relayer outside the job protocol (`POST /v1/chat`). The request that is passed on, the turn that is read back, and its price: the provider's cost of the call and a margin. Not a job, and not settled by the contract |
| `bids.py` | A provider's standing bid per task class: rolling upstream cost and pass rate, a margin, and a floor at expected cost |
| `mpp_access.py` | Buys one model answer over MPP with pympp. Refuses to start without a daily cap, a per-call maximum and a session deposit cap; intent `charge` (default) or `session` per upstream service |
| `mpp_directory.py` | The cached directory listing, its refresh, unpaid 402 quotes, and the pricing table. Cannot pay |
| `caller.py` | The caller SDK: typed data to sign, the signed proposal request (`sign_request`, a `JobRequest` in the `VerifiedWorkMarket` domain that proves the caller key is asking, so that a relayer may ask providers before the job is signed), a check of what a relayer proposes, and verification of the `JobSettled` event. Opens nothing on-chain |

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
else asks meanwhile is refused, and only a delivered answer closes the breaker. For the session intent,
the closing and replacing of a spent channel (`SessionChannels`, below). Not tested against a real
service: every MPP test uses a mocked one, and the session tests run pympp's own voucher and close
signing with only the on-chain open transaction stubbed.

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
before. `python -m vw_client.selection_eval` reports both.

### Several providers in one container

`provider_runner.py` starts one `provider_cli serve` process per provider from one JSON file, restarts a
process that exits (the delay doubles from 1 second up to 60 and falls back after a minute of uptime),
stops them all on SIGTERM, and prefixes every line they print with the provider's name. `GET /healthz`
on 127.0.0.1:9100 answers 200 when every provider's process runs and answers `GET /v1/provider` with 200,
and 503 with the failing provider named otherwise. A provider answers `GET /v1/provider` with 503 and the
reason while it cannot buy a model call: its upstream breaker is open, today's spend is within
`per_call_max` of `daily_cap`, or a spent session channel cannot be replaced. The runner reports such a
provider as `unavailable` with that reason and does not restart it, because a restart would clear its
breaker and its daily ledger, which live in memory; an orchestrator acting on the health check should
alert on it, not replace the container. The provider configs are inline in that one file, so that one
check covers the whole set: every provider listens on 127.0.0.1 on its own port, has its own signing
key and its own `access_token_env`, and on chain 4217 says `"allow_mainnet": true` and uses neither
recorded answers nor `allow_unfunded_jobs`. Each process gets the environment minus the secrets that
only other providers name. The module docstring has the format.

    python -m vw_client.provider_lineup lineup.json --out providers.json   # short lineup -> runner config
    python -m vw_client.provider_runner check    --config providers.json   # builds every node, starts nothing
    python -m vw_client.provider_runner serve    --config providers.json   # or --config-env VW_PROVIDERS_JSON
    python -m vw_client.provider_runner register --config providers.json [--only NAME ...]

`provider_lineup.py` turns one line per provider (name, directory service id or URL, model, family,
roles, intent, max_tokens, port, KMS key) plus shared settings into the runner's file, checked against
the cached MPP directory and the recorded 402 quotes: the service lists the intent, the currencies are
among its assets and offered for that intent, and the recorded quote is within `per_call_max`. It prints
the variables to set. `examples/provider-lineup.example.json` has placeholder values only.

The image is `client/Dockerfile.providers` (`docker build -f client/Dockerfile.providers .` from the
repository root): the locked `market` (uvicorn included), `mpp` and `kms` extras, run as a non-root user, with
no key, token or config inside. Its default command reads the runner config from `VW_PROVIDERS_JSON`.

Registration is a separate command, not part of start-up. A registration is signed and changes what
the relayer stores; an approved provider that registers with changed details goes back to pending.
Because every provider keeps its access token in a variable, a restarted process still holds the token
its registration signed, and nothing has to be registered again after a restart. Run `register` when a
provider is added or its endpoint, roles, task classes or family change, then approve it.

Session providers keep their open channel in `channel_store`, by default
`/data/providers/<name>/channels.json`, so that a restarted process signs vouchers on the channel it
opened instead of opening another. One deposit is at most `session_deposit_cap`, which also caps what the
channel's vouchers may authorize in total, and pympp neither closes a channel nor opens another by
itself. So before each call the provider looks for a channel whose vouchers authorize more than
`session_deposit_cap - per_call_max` (it cannot pay for another call), whether it was spent in this
process or found in the file at start. It gets a fresh challenge with one unpaid request, signs a
cooperative close at the amount the vouchers already authorize, and POSTs it to the service, which
settles that amount and returns the rest of the deposit to the payer; the call then opens a new channel.
The close runs under pympp's lock for that channel and inside the provider's call lock, so a voucher is
never signed on a channel being closed and a channel is never closed twice. When the service does not
confirm the close, the channel is still dropped from the file and a new one opened: the old one's
vouchers stay redeemable by the service, and its unauthorized remainder, under `per_call_max`, stays
locked in escrow until the service closes the channel or the payer requests the close on chain and
withdraws after the grace period. A spent channel whose last top-up has an unknown outcome is left in
place, as pympp requires, and the provider reports itself unavailable until an operator reconciles it.
The file lives as long as its volume: a new container without it opens new channels, and the old
deposits stay locked in escrow the same way.

## The benchmark (`benchmark.py`)

Runs up to 100 reviewed examples through several ways of getting an answer and reports what a switch
would change: the current system (read from a column), one low-cost model alone, the checked pipeline
(two low-cost models of different vendor families, a mid model when they differ, a trusted model when the
mid model matches neither) and, optionally, one expensive model alone. It is meant to run on the buyer's
machine against the buyer's own endpoint; nothing leaves the machine except the model calls.

```
uv run python -m vw_client.benchmark demo --case orders --out demo-orders/       # offline, scripted models
uv run python -m vw_client.benchmark demo --case invoices --out demo-invoices/
uv run python -m vw_client.benchmark run --examples examples.jsonl --task task.json --config config.json --out report/
```

`run` writes `report.json` (complete), `report.md` and `report.html` (one self-contained printable page) and
prints the scorecard. Exit status 0: complete; 3: the run stopped at the spending ceiling and the report is
marked partial; 2: the inputs cannot be used. The module docstring describes the input files; a `demo` run
writes a complete set of them (`examples.jsonl`, `task.json`, `config.json`, `catalog.csv`, `recorded/`), and
`examples/benchmark-config.mpp.example.json` is a configuration for a live run with models bought over MPP
(the default `kind`, configured like a provider's upstream access through `provider_cli.build_access`;
it needs the payer key named by `payer_key_env` in the environment), and
`examples/benchmark-config.example.json` one for an OpenAI-compatible endpoint (`kind: "openai"`). Without
posted token prices an MPP model's ceiling counts each call at its `limits.per_call_max`.

## The service SDK (`impolite.py`)

```python
from vw_client import Impolite
client = Impolite(api_key, "https://service.example")
client.answer("...")                                   # POST /v1/answers; raises ServiceError
ref = client.shadow(task, their_answer, their_cost=0.004)   # never raises; sent in the background
client.label(ref, "the reviewed answer")               # by the reference shadow() returned
client.benchmark(task, examples, wait=True)            # POST /v1/benchmarks, then polls the status
client.close()                                         # sends what is queued, then stops
```

`shadow` puts the item on a bounded queue (`queue_size`, 1000) that one background thread sends and
returns at once; a full queue drops the item and counts it in `client.stats["dropped"]`, a failed send is
counted in `stats["failed"]` and not retried. Only the standard library is used.

| Piece | What it does |
|---|---|
| Canonicalisation | A fixed menu: `exact`, `casefold`, `numeric` (with `tolerance`), `catalog` (one of the ids in a catalog file). An answer not in an allowed form is no answer. Two models agree when their canonical answers are equal; the tolerance applies to scoring against the label only |
| Exclusions | Examples left out are counted by reason: `missing_label`, `label_not_in_allowed_form`, `empty_input`, `duplicate_id`, `unknown_severity`, `marked: <reason>` (the `exclude` column), `over_limit` |
| Spending ceiling | Checked before every call against the call's worst case at the posted prices in the configuration (every prompt byte counted as a token, the whole `max_tokens` of output). A call that might not fit is not made: the run stops, the example in progress is dropped, and the report says PARTIAL |
| Checked arm | The outcome of each example (which rung decided, the fee) comes from `settlement.expected_event`, the mirror of the contract's settlement rule, at the `fee_bps` and `flat_fee_units` in the configuration. Neither has a default |
| Scorecard | Per arm: eligible, excluded, missing, correct, final wrong, critical wrong; mistakes fixed and new mistakes against current (never netted); wrong agreements and escalations by rung; model spend of every attempt; settlement cost on its own lines (percentage fee, flat fee, estimated gas, and the flat fee's share of the total); total cost per correct result; break-even cost of a new error. Intervals are 95% Wilson; differences use Newcombe's method on the two Wilson intervals, and the report says when the sample cannot tell two arms apart |
| Changed answers | Every example where an arm differs from current, new mistakes first, by severity and then by arm |
| Decision | `keep current`, `collect more evidence` or `test a limited switch`, by `DECISION_RULES` (printed in every report), never by a model |
| Demo data | `benchmark_demo.py`: 100 synthetic order lines (pack-size and unit traps against a 16-entry catalog) and 100 synthetic invoices (partial payments, credit notes), labels right by construction, and scripted models with set error rates. Not real data and not a measurement of any model |

What is measured and what is estimated is stated in every report: counts are measured; model spend is
measured from the endpoint's reported token usage at the configured prices (computed from a token estimate
for scripted or recorded outputs); the current system's cost is what the buyer supplies per call, or
unknown; fees are an estimate at the configured contract terms with each provider priced at what its model
call cost.

## Not done

- The reference job model moves no real token: its ledger is inside `MemoryBackend`.
- No live benchmark has been run.
- No prompt encryption. Prompts go to providers in the clear and only `specHash` reaches the backend.
- No batched lane (SPEC section 3) and no audit sampling (SPEC section 4).
- `OpenAICompatProvider` is only exercised against a mocked HTTP call. No retries, no streaming.
- Providers are called one after the other in one process; there is no concurrency and no
  wall-clock timeout on a provider.
- Answers are compared exactly after SPEC canonicalisation. `6997.` and `6997`, `1,000` and `1000`,
  or `Paris` and `paris` are different answers.
