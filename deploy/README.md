# deploy

What one always-on instance of the service needs. Nothing in this directory has been deployed.

- `aws/`: a Terraform module for the lean AWS setup (one ECS Fargate task, RDS PostgreSQL, Secrets Manager,
  role keys in KMS, HTTPS through a Cloudflare Tunnel). Validated with `terraform validate`, never planned or
  applied. Its README has the variables, the apply order, the image push and the cost table.
- This file: the image, the start command, the health check, the database, every environment variable, what a
  mainnet launch must set, and what has not been verified.

## Image, start command, health check

- Image: `service/Dockerfile`, built from the repository root (`docker build -f service/Dockerfile -t vw-service .`).
  It includes `boto3`, so role keys can be in AWS KMS.
- Start command (the image's default): `uvicorn vw_service.app:app --host 0.0.0.0 --port ${PORT:-8000}`.
  One process, one worker: do not pass `--workers`.
- Health check: `GET /healthz`. 200 with `"status": "ok"` when the database answers, 503 while it does not.
  The image has a Docker `HEALTHCHECK` on it.
- Admin commands run in the same environment as the service: `python -m vw_service.admin <command>`
  (`create-key`, `list-batches`, `list-mpp-payments --refunds`, `send-status`, ...). None of them sends a
  transaction.

## Exactly one instance

Run one task and no autoscaling. The service keeps per-process state: the job backend of evaluations and
benchmarks is in memory, an instance that starts marks another's unfinished evaluations and benchmarks as
failed, and the settlement watcher, the benchmark purge timer and the sender are threads of the one process.
Money and limits stay correct on a shared Postgres (every write transaction takes one advisory lock, and the
sender holds a lease row while it sends), but two instances would fail each other's running work.

## Database

- Set `DATABASE_URL` (or `VW_DATABASE_URL`, which wins) to a `postgresql://` URL. Without it the image writes
  SQLite to `/data`, which does not survive a new task.
- There is no migration tool and no migration step. Every table is created at start (`CREATE TABLE IF NOT
  EXISTS`), in one advisory-locked transaction per module. Columns added after a table's first release are
  added at start to a database that lacks them: the market tables through `market_store.MIGRATIONS`, and
  `benchmarks.access_hash` (new in this release) with `ADD COLUMN IF NOT EXISTS`. New in this release:
  `mpp_payments`, `mpp_replay`, `market_sends`, `market_send_state`. Nothing is ever dropped or rewritten, so
  an older image still starts on a newer database.
- The service keeps one connection and reopens it when the server drops it. The database user needs to
  create tables in its schema; nothing else.
- Take a snapshot before the first start of a new release. Rolling back the image does not roll back data.

## Environment variables

Read once, from the environment the process starts with. The service reads no `.env` file. Values are not
given here on purpose. "Secret" means: inject it from a secret store, never from a file in the image.

### Process and storage

| Variable | Required | Meaning |
|---|---|---|
| `PORT` | no (8000) | port to listen on |
| `DATABASE_URL` / `VW_DATABASE_URL` | yes in any deployment | Postgres URL. Secret |
| `VW_DB_PATH` | no | SQLite path when no URL is set (the image sets `/data/vw_service.sqlite3`) |
| `VW_MODE` | yes for the market | `recorded` (default), `live`, or `market` |
| `VW_BEHIND_PROXY` | yes behind any proxy or tunnel | trust `X-Forwarded-For` for per-address limits |
| `VW_TRUSTED_PROXY_HOPS` | with the above (1) | number of proxies in front |
| `VW_CORS_ORIGINS` | no | comma-separated origins allowed to call from a browser |
| `VW_TASK_CLASSES` | no | comma-separated task classes; the first is the default class |
| `VW_MAX_PROMPT_CHARS`, `VW_MAX_BODY_BYTES` | no (4000, 524288) | request limits |
| `VW_AGENT_RUNS` | no (off) | enable [capped prepaid steps](../service/AGENT_RUNS.md) after all market workers have upgraded |
| `VW_ANSWER_WAIT_SECONDS` | no (25) | answers still running after this are `202` with a URL to poll; keep it below API Gateway's 30 seconds |
| `VW_RATE_PER_KEY_PER_MINUTE`, `VW_RATE_PER_IP_PER_MINUTE` | no (120, 60) | rate limits |
| `AGENT_ECONOMY_DIR` | recorded mode only | checkout holding the recorded model calls |

### Market mode (`VW_MODE=market`)

| Variable | Required | Meaning |
|---|---|---|
| `VW_MARKET_SETTLEMENT_ADDRESS` | yes | the `WorkSettlement` proxy |
| `VW_MARKET_BACKEND` | no (`chain`) | `chain`, or `memory` for local trials (settles nothing) |
| `VW_MARKET_RPC_URL` | yes with `chain` | JSON-RPC URL of a node. Secret when it carries an API key |
| `VW_MARKET_TOKEN` | no (OUSD) | the settlement token |
| `VW_MARKET_CHAIN_ID` | yes when sending; recommended always | the chain the node must be on; the service refuses to start on another |
| `VW_MARKET_ALLOWED_CHAINS` | no (`31337,42431`) | chains the service may run on |
| `VW_MARKET_ALLOW_MAINNET` | yes for 4217 | without it, 4217 among the allowed chains refuses to start |
| `VW_MARKET_TOKEN_KEY` | yes with `chain` | 32-byte key (64 hex digits) that encrypts provider access tokens at rest. Secret |
| `VW_MARKET_TOKEN_KEY_ENV` | no | another NAME for the variable above |
| `VW_MARKET_CUSTODIAL_KMS_KEY` | one of these two for the API-key, trial and MPP paths | KMS key id, alias or ARN of the custodial caller |
| `VW_MARKET_CUSTODIAL_KEY` | (the other) | the custodial caller's local key. Secret. Tests and testnet only |
| `VW_MARKET_CUSTODIAL_KEY_ENV` | no | another NAME for the variable above; empty: no local custodial key |
| `VW_MARKET_AUTO_APPROVE` | no (off) | approve provider registrations without an operator |
| `VW_MARKET_CROSS_FAMILY`, `VW_MARKET_LADDER` | no (on) | pair across model families; use the mid rung |
| `VW_MARKET_FLUSH_INLINE` | no (on) | build a settlement batch after every job |
| `VW_MARKET_WATCH_SECONDS` | no (30) | how often the queue and the deadlines are looked at; 0: never on a timer |
| `VW_MARKET_POST_MARGIN` | no (300) | seconds before a trusted window ends at which an unsettled answer is posted |
| `VW_MARKET_REVEAL_WINDOW` | no (120) | seconds providers have to reveal |
| `VW_MARKET_MAX_FEE_BPS` | no (200) | the highest contract fee the relayer will work under |
| `VW_MARKET_MEMORY_FEE_BPS` | no (200) | memory backend only |
| `VW_MARKET_JOBS_PER_IP_PER_MINUTE` | no (20) | proposals per requester address |
| `VW_MARKET_OPERATOR_KEY_IDS`, `VW_MARKET_OPERATOR_CALLERS` | set them if the operator sends traffic | the operator's own API keys and caller addresses, so that its traffic is never counted as customer traffic |
| `VW_MARKET_STATS_CACHE_SECONDS` | no (60) | cache of `/v1/stats` |
| `VW_MARKET_ALLOW_LOOPBACK_HTTP` | never in a deployment | local development: providers on `http://127.0.0.1` |
| `VW_MARKET_LOCAL_PROVIDER_ENDPOINTS` | no (none) | exact `http://127.0.0.1:PORT` URLs of the operator's providers in a sidecar of the same task |

### Sending (`VW_MARKET_SEND=1`, off by default)

| Variable | Required | Meaning |
|---|---|---|
| `VW_MARKET_SEND` | to send | the service signs and submits its settlement, pull and post transactions |
| `VW_MARKET_RELAYER_KMS_KEY` | one of these two when sending | KMS key id, alias or ARN of the relayer |
| `VW_MARKET_RELAYER_KEY` | (the other) | the relayer's local key. Secret. Tests and testnet only |
| `VW_MARKET_RELAYER_KEY_ENV` | no | another NAME for the variable above |
| `VW_MARKET_MAX_FEE_PER_GAS` | yes when sending | refuse to send above this fee per gas (the node's gas price units) |
| `VW_MARKET_MAX_PRIORITY_FEE_PER_GAS` | no | cap on the priority fee |
| `VW_MARKET_MAX_GAS` | no (30000000) | refuse a transaction that needs more gas; at most 30000000 |
| `VW_MARKET_DAILY_GAS_USD` | yes when sending | stop sending for the UTC day once this much was spent on gas |
| `VW_MARKET_FEE_TOKEN` | no (the settlement token) | the stablecoin gas is paid in; `none`: a plain EIP-1559 transaction |
| `VW_MARKET_STUCK_SECONDS` | no (60) | replace a transaction with no receipt after this long |
| `VW_MARKET_SEND_SECONDS` | no (10) | how often unsent batches are looked at |
| `VW_MARKET_SEND_ATTEMPTS` | no (3) | failures after which a batch is left for the operator |

There is no variable for the contract owner's key. The owner's actions (upgrade, fee, caps, allowlists) are
never done by the service, and the key must not be placed in its environment, its secrets or its roles.

AWS credentials are not configuration either: `boto3` takes them from its default chain, which on ECS is the
task role. Do not set `AWS_ACCESS_KEY_ID` or `AWS_SECRET_ACCESS_KEY` on the task. A KMS key named by ARN
carries its region; one named by id or alias uses the task's region.

### MPP payments (stock clients)

| Variable | Required | Meaning |
|---|---|---|
| `VW_MPP_RECIPIENT` | to take MPP payments | the address that receives them. Empty: no MPP path |
| `MPP_SECRET_KEY` | with the above | at least 32 characters; binds the challenges this service issues. Secret |
| `VW_MPP_SECRET_KEY_ENV` | no | another NAME for the variable above |
| `VW_MPP_CURRENCY` | no | the token; default the market token in market mode, else OUSD |
| `VW_MPP_CHAIN_ID` | no (4217) | the chain payments are made on |
| `VW_MPP_RPC_URL` | outside market mode | node the transfer is read from; default `VW_MARKET_RPC_URL` in market mode |
| `VW_MPP_REALM` | no (`verified-work`) | the realm in challenges; use the public host |
| `VW_MPP_CHALLENGE_SECONDS` | no (300) | how long a challenge, and its price, stays valid |
| `VW_MPP_MARGIN_BPS` | no (1000) | margin on top of the worst-case cost of an answer |

### Benchmarks

| Variable | Required | Meaning |
|---|---|---|
| `VW_BENCHMARK_CONFIG` | to offer benchmarks | path of the benchmark configuration file (models, arms, prices). It names the variables that hold each upstream model API key; those are secrets too |
| `VW_BENCHMARK_DATA_KEY` | with the above | 32-byte key that seals stored reports; without it benchmark creation answers 503. Secret |
| `VW_BENCHMARK_DATA_KEY_ENV` | no | another NAME for the variable above |
| `VW_BENCHMARK_PRICE_USD` | no (49) | the fixed price |
| `VW_BENCHMARK_MAX_EXAMPLES`, `VW_BENCHMARK_MAX_BUDGET_USD` | no (100, 5) | limits of one benchmark |
| `VW_BENCHMARK_RETENTION_DAYS`, `VW_BENCHMARK_PURGE_SECONDS` | no (30, 3600) | how long a report is kept; how often expired ones are removed |
| `VW_BENCHMARK_UNPAID_PER_KEY` | no (1) | unpaid benchmarks one API key may have |

### Recorded and live modes (not the market)

| Variable | Required | Meaning |
|---|---|---|
| `VW_PRICE_LOW_COST_MICRO`, `VW_PRICE_TRUSTED_MICRO`, `VW_FEE_BPS` | no | posted prices and fee of the non-market modes |
| `VW_PAIRING`, `VW_PAIR_EXPLORE_BPS`, `VW_PAIR_MIN_JOBS`, `VW_PAIR_PRIOR_WEIGHT` | no | pair selection |
| `VW_BASELINE_MARGIN_BPS`, `VW_BASELINE_LOW_COST_MODEL`, `VW_RECORDED_LOW_COST_MODELS` | no | baseline and recorded models |
| `VW_TRAIN_JOBS_PER_KEY_PER_CLASS_PER_DAY`, `VW_TRAIN_JOBS_PER_KEY_PER_CLASS_PER_WINDOW`, `VW_TRAIN_KEY_SHARE_BPS`, `VW_TRAIN_SHARE_MIN_KEYS`, `VW_TRAIN_WINDOW_DAYS`, `VW_TRAIN_FEW_KEYS_JOBS_PER_KEY` | no | limits on what one key may teach the selection statistics |
| `VW_TRIAL_RUNS_PER_IP_PER_DAY`, `VW_TRIAL_DAILY_SPEND_CAP_USD`, `VW_TRIAL_EVAL_MAX_ITEMS`, `VW_EVAL_MAX_ITEMS` | no | free trials and evaluations |
| `VW_LIVE_BASE_URL`, `VW_LIVE_API_KEY` (secret), `VW_LIVE_LOW_COST_MODELS`, `VW_LIVE_TRUSTED_MODEL`, `VW_LIVE_LOW_COST_USD_PER_MTOK_IN`, `VW_LIVE_LOW_COST_USD_PER_MTOK_OUT`, `VW_LIVE_TRUSTED_USD_PER_MTOK_IN`, `VW_LIVE_TRUSTED_USD_PER_MTOK_OUT`, `VW_LIVE_DAILY_SPEND_CAP_USD`, `VW_LIVE_KEY_DAILY_SPEND_CAP_USD` | all, in live mode | the service refuses to start in live mode without every one |
| `VW_LIVE_REQUEST_SPEND_CAP_USD`, `VW_LIVE_MAX_TOKENS` | no | per-request limits in live mode |

A wrapped provider is a separate process (`python -m vw_client.provider_cli`) with its own JSON config, which
names its variables itself (by default `VW_PROVIDER_KEY` or a `kms_key`, `VW_PROVIDER_RPC_URL`, and the payer
key of its upstream MPP payments). See `../client/README.md`.

## What an operator must set for a mainnet launch

Plain environment:

- `VW_MODE=market`
- `VW_MARKET_SETTLEMENT_ADDRESS` (the mainnet proxy; today the contract is deployed on testnet only)
- `VW_MARKET_CHAIN_ID=4217`, `VW_MARKET_ALLOWED_CHAINS=4217`, `VW_MARKET_ALLOW_MAINNET=1`
- `VW_MARKET_CUSTODIAL_KMS_KEY` (key id, alias or ARN)
- `VW_MARKET_OPERATOR_CALLERS` and `VW_MARKET_OPERATOR_KEY_IDS`, if the operator sends any traffic itself
- `VW_MPP_RECIPIENT`, and `VW_MPP_REALM` set to the public host
- `VW_BEHIND_PROXY=1` and `VW_TRUSTED_PROXY_HOPS`
- for benchmarks: `VW_BENCHMARK_CONFIG`
- to let the service send its own transactions: `VW_MARKET_SEND=1`, `VW_MARKET_RELAYER_KMS_KEY`,
  `VW_MARKET_MAX_FEE_PER_GAS`, `VW_MARKET_DAILY_GAS_USD`

Secrets:

- `DATABASE_URL`
- `VW_MARKET_RPC_URL` (when the URL carries a key)
- `VW_MARKET_TOKEN_KEY`
- `MPP_SECRET_KEY`
- `VW_BENCHMARK_DATA_KEY`, and the upstream model API keys the benchmark configuration names

Outside the environment:

- Two KMS keys (`ECC_SECG_P256K1`, `SIGN_VERIFY`), one per role, with the task role allowed `kms:Sign` and
  `kms:GetPublicKey` on exactly those two. The service prints each role's address in `GET /v1/info`.
- The custodial caller's address funded and locked at the contract (a channel whose payee is the contract).
  MPP and API-key answers are paid from that credit; MPP income arrives at `VW_MPP_RECIPIENT`, and moving it
  into the caller's credit is the operator's job. With automatic refunds that recipient is the custodial
  address itself, and refunds are paid out of its liquid balance: leave enough of the day's MPP income there.
- The relayer's address funded with the fee token, if sending is on.
- Somebody watching the log for `ALERT sender:` and `ALERT refunds:`, and for refunds owed
  (`admin list-mpp-payments --refunds`).
- For automatic MPP refunds (`VW_MPP_AUTO_REFUND=1`): `VW_MPP_RECIPIENT` set to the custodial caller's address
  (the service refuses to start otherwise), `VW_MARKET_MAX_FEE_PER_GAS`, and optionally `VW_MPP_REFUND_DAILY_USD`.

## Not verified without a real payment or a real chain

Everything below is tested only against scripted stand-ins (`service/tests/fake_mpp_rpc.py`, the `FakeChain`
of `service/tests/test_sender.py`, the `FakeKms` of `client/tests/test_signers.py`):

- That a real Tempo node returns receipts, logs and transactions in the shape pympp's verifier accepts for a
  `transferWithMemo`, including the memo that binds a transfer to a challenge.
- Interoperability with stock clients other than pympp 0.32 (the TypeScript `mppx` in particular), and with
  the directory's own checks (`pnpm generate:discovery`, `npx mppx discover validate`), none of which were run.
- That clients have `eth_sendRawTransactionSync` on the node they use (the service does not need it).
- The 402 round trip through a real HTTPS proxy or tunnel (header sizes, `WWW-Authenticate` passing intact).
- KMS: a real `kms:Sign` reply, IAM as written in `aws/`, and signing latency per job (one KMS call per
  signature on the custodial path).
- The sender on a real chain: Tempo's gas price unit (taken to be 1e-18 USD per gas, which the daily cap's
  worst-case reservation depends on; the recorded spend uses the receipt), its rules for replacing a pending
  transaction, the 60,000 gas added to the estimate for a Tempo transaction, and its behaviour under a
  reorganisation.
- Refunds: the automatic refund sender (`mpp_refunds.py`) is tested only against the scripted node. No refund
  has been sent on a real chain; the KMS-signed Tempo transfer, its gas estimate and the 60,000 extra gas are
  unverified there.
