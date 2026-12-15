# vw_service

The hosted HTTP API for the verified work market prototype: the way to use the pipeline without running
`vw_client` yourself. A caller sends a task that has one checkable answer. Two low-cost models answer
independently; if their canonical answers match, that is the result; if not, a trusted (expensive) model
settles it. The caller pays per verified answer out of prepaid credit.

Status: prototype. The default build answers only recorded example tasks, takes no payments and has had
no external review. Do not put it on the public internet as it is.

Each request runs one job through `vw_client.run_job` on a `MemoryBackend` that the service holds, so
the payment rules are exactly the ones in `../SPEC.md` section 2. The pair of low-cost models is
chosen by expected agreement (`vw_client.selection`, described in `../client/README.md`), per task
class, from statistics that billed `/v1/answers` jobs build up in the database.

## Measured on the recorded tasks (synthetic tasks, n = 180)

Default pool of five low-cost models, one task class per task type, tasks in id order, five runs with
different random seeds. Only billed `/v1/answers` jobs train provider selection (see Security), so the
result depends on how much such history the database holds:

| | Correct | Model cost, 180 tasks (USD) | Per job (USD) | Passed by agreement |
|---|---|---|---|---|
| 180 `/v1/answers` calls from one key, starting with an empty database | 176 to 177 | 0.482 to 0.626, mean 0.528 | 0.0029 | 115 to 127 |
| `/v1/evaluations` on an empty database (nothing learned: pairs are random) | 176 to 177 | 0.750 to 0.891, mean 0.833 | 0.0046 | 47 to 64 |
| `/v1/evaluations` after those 180 answers (same tasks, so selection was learned in-sample) | 176 to 177 | 0.429 to 0.593, mean 0.489 | 0.0027 | 123 to 136 |
| Trusted model alone (`claude-sonnet-5-5`) | 175 (97.2%) | 0.969 | 0.0054 | n/a |
| One low-cost model alone (`openai-gpt-oss-120b`) | 151 (83.9%) | 0.047 | 0.0003 | n/a |

So on this data the pipeline is as accurate as the trusted model, at a bit over half its model cost
once it has history, and at about 85% of it with none. A new deployment therefore shows its worst
numbers on the evaluation page until keyed traffic has trained it. It does not reach the best pair per
task type chosen with hindsight (0.425 USD for the 180). `../client/README.md` has the held-out numbers
and the learning curve. These are synthetic tasks; no real workload has been tested.

## Run locally

Requires uv and, for the default recorded mode, a checkout of
https://github.com/koko1123/agent-economy beside this repository (or at `AGENT_ECONOMY_DIR`).

```
uv sync
uv run uvicorn vw_service.app:app                                  # http://127.0.0.1:8000, recorded mode
uv run python -m vw_service.admin create-key --label me            # prints the key once
uv run python -m vw_service.admin add-credit --key-id 1 --usd 5
uv run pytest -q
uvx ruff check . && uv run --with mypy mypy --strict src
```

The database is `vw_service.sqlite3` in the working directory unless `VW_DB_PATH`, a database URL (see
Deploy) or `--db` for the admin CLI says otherwise. Run a single process: the job backend lives in
process memory.

## Deploy

`Dockerfile` builds the service on `python:3.12-slim` with uv, runs it as a non-root user, listens on
`PORT` (8000 without it) and has a health check on `/healthz`. The build context is the repository
root, because the service depends on `../client`:

```
docker build -f service/Dockerfile -t vw-service .
docker run -p 8000:8000 -e DATABASE_URL=postgresql://USER:PASSWORD@HOST:5432/NAME vw-service
docker exec CONTAINER python -m vw_service.admin create-key --label first    # same environment, same database
```

What a deployment has to provide:

| Variable | Needed | Why |
|---|---|---|
| `PORT` | set by most platforms | the port to listen on |
| `DATABASE_URL` (or `VW_DATABASE_URL`, which wins) | yes, wherever the filesystem does not survive a deploy | a `postgres://` or `postgresql://` URL. Without it the image writes SQLite to `/data/vw_service.sqlite3`, and keys, credit, receipts and selection statistics are lost with the container unless `/data` is a persistent volume |
| `VW_BEHIND_PROXY=1` | yes, behind the platform's router | otherwise every caller shares the router's address, and with it one rate limit and one trial allowance. Set `VW_TRUSTED_PROXY_HOPS` to the number of proxies in front |
| `VW_CORS_ORIGINS` | if a web page on another origin calls the API | comma-separated origins |
| `AGENT_ECONOMY_DIR` | recorded mode only | the recorded model calls are not in this repository or in the image. Mount a checkout of github.com/koko1123/agent-economy at `/agent-economy` (where the image looks by default) or point this at one. Without it the service starts, `/healthz` says `"providers_ready": false`, and every answer request gets 503 `providers_unavailable` |
| `VW_MODE=live` and the `VW_LIVE_*` variables | live mode only | see Configuration; the service refuses to start if a spend cap is missing |

Storage is behind one small interface (`db.py`): SQLite by default, Postgres (psycopg 3) when the URL
says so. Every statement is written once, in SQL both accept, so the SQLite tests exercise the SQL
that Postgres runs. The tests in `tests/test_backends.py` run on both engines and skip the Postgres
half unless `VW_TEST_POSTGRES_URL` names a local server. Tables are created at startup; there are no
migrations. On Postgres the service keeps one connection, reopens it if the server drops it, and takes
one advisory lock per write transaction, so check-then-write steps (rate windows, training caps) stay
exact across connections. `/healthz` returns 503 while the database does not answer.

Run one instance. Two instances on one Postgres database keep the money and the limits correct, but
each has its own in-memory job backend, and an instance that starts marks the other's unfinished
evaluations as failed.

## Units

- `charged`, `fee`, `max_price`, `balance` and every price are integer micro-dollars (1 USD = 1000000).
  Credit and charges are never floats.
- `model_cost_usd` is what the model calls really cost, as a JSON number in USD. It is tracked internally
  in integer nano-dollars because one call costs far less than a micro-dollar. It is reported for
  comparison and is not what the caller pays.
- `fee` is the whole fee kept by the operator for the job. Half of it is already inside `charged`; the
  other half was taken from what the providers received.

## Endpoints

Errors always have the shape `{"error": {"code": "...", "message": "...", ...}}`. Every response carries
an `X-Request-Id` header. `POST` bodies need a `Content-Length` and are limited in size (413).

### GET /healthz

```
curl -s http://127.0.0.1:8000/healthz
{"status":"ok","version":"0.1.0","mode":"recorded","providers_ready":true,"database":"sqlite"}
```

503 with `"status":"database_unreachable"` while the database does not answer.

`providers_ready` is false when recorded mode cannot find its data; the answering endpoints then
return 503 `providers_unavailable`.

### GET /v1/info

Mode, model names, the allowed task classes, the pairing rule, the placeholder prices and the limits,
for an onboarding page.

```
curl -s http://127.0.0.1:8000/v1/info
```

### GET /v1/examples?limit=6&offset=0

A slice of the recorded tasks: `{mode, total, examples: [{id, task_class, prompt, expected}]}`. In
recorded mode these are the only prompts the service answers. `limit` is 1..50. Empty in live mode.

```
curl -s "http://127.0.0.1:8000/v1/examples?limit=2"
```

### POST /v1/try

One job, no key, for the onboarding page. Body: `{"prompt": "...", "task_class": null,
"max_price": null}`. Same response as `/v1/answers`, plus `"billed": false` and
`"trial": {"runs_left_today": N}`. `charged` is what a key would have been charged; nobody is.

Limits: 5 runs per address per UTC day (429 `trial_limit_reached`), a shared daily budget of real model
cost across all unkeyed use (429 `trial_budget_exhausted`, "the shared trial budget for today is used
up"), and the prompt length cap (422 `prompt_too_long`). A prompt the service cannot answer does not
use up a run.

```
curl -s -X POST http://127.0.0.1:8000/v1/try -H 'Content-Type: application/json' -d @prompt.json
{"answer":"6997","status":"resolved","providers":[{"name":"google-gemma-3-27b-it","role":"low_cost","answered":true,"matched_final":false},{"name":"openai-gpt-6-luna","role":"low_cost","answered":true,"matched_final":false},{"name":"claude-sonnet-5-5","role":"trusted","answered":true,"matched_final":true}],"charged":101000,"fee":2000,"receipt_id":"rcpt_...","model_cost_usd":0.004371,"baseline":{"trusted_model_cost_usd":0.003784},"billed":false,"trial":{"runs_left_today":4}}
```

(`prompt.json` holds `{"prompt": "<text of a recorded example>"}`; the prompts contain newlines, so a
file is easier than quoting them in the shell.)

### POST /v1/answers

One job, billed to the key. Needs `Authorization: Bearer <key>`.

| Field | Meaning |
|---|---|
| `prompt` | the task; up to `VW_MAX_PROMPT_CHARS` characters |
| `task_class` | optional; must be one of the operator's task classes (`task_classes` in `/v1/info`), otherwise 422 `unknown_task_class` with the `allowed` list. Callers cannot create classes. When omitted, a recorded example runs in the class of its task type (`arith`, `string`, `trace`) and anything else in the first allowed class. Provider and pair records are kept per class |
| `max_price` | optional; the most the job may cost, in micro-dollars. It is the job's budget and must cover both low-cost providers and the trusted one with fees (`required_budget` in `/v1/info`), as the SPEC requires. Default: exactly that amount |

The key must hold the whole budget before the job runs (402 `insufficient_credit`, with `balance` and
`required`), but is debited only what the job charged: both low-cost prices on agreement, the trusted
price plus any low-cost provider that matched it on escalation, and nothing for `no_answer`.

```
curl -s -X POST http://127.0.0.1:8000/v1/answers -H "Authorization: Bearer $VW_KEY" \
  -H 'Content-Type: application/json' -d @prompt.json
{"answer":"95095","status":"agreed","providers":[{"name":"google-gemma-3-27b-it","role":"low_cost","answered":true,"matched_final":true},{"name":"openai-gpt-6-luna","role":"low_cost","answered":true,"matched_final":true}],"charged":20200,"fee":400,"receipt_id":"rcpt_...","model_cost_usd":0.00054662,"baseline":{"trusted_model_cost_usd":0.00463},"billed":true}
```

`status` is `agreed`, `resolved` (settled by the trusted model) or `no_answer`. `providers` lists the
models that were asked; the trusted model appears only when the job escalated.
`baseline.trusted_model_cost_usd` is what the trusted model alone costs on this task; it is known in
recorded mode and `null` in live mode. Other errors: 401 `missing_api_key` /
`invalid_api_key`, 422 `not_a_recorded_example` ("this demo build only answers the recorded example
tasks"), 422 `max_price_too_low`, 422 `unknown_task_class`, 429 `rate_limited`, and in live mode 429
`key_spend_cap_reached` (the key's daily model spend cap) and 503 `upstream_budget_exhausted`.

### POST /v1/evaluations and GET /v1/evaluations/{id}

"See it on your own data." Upload a JSON list of `{"prompt", "expected"}` (1..50 items with a key,
1..5 without), or `{"items": [...], "task_class": "..."}`. Returns 202 with an id; the items run as a background job.

```
curl -s -X POST http://127.0.0.1:8000/v1/evaluations -H "Authorization: Bearer $VW_KEY" \
  -H 'Content-Type: application/json' -d @items.json
{"id":"eval_...","status":"queued","items_total":8,"answerable":8,"status_url":"/v1/evaluations/eval_..."}

curl -s http://127.0.0.1:8000/v1/evaluations/eval_... -H "Authorization: Bearer $VW_KEY"
```

The result has `status` (`queued`, `running`, `done`, `failed`), `items_done`, and when done:

- `summary`: `items`, `evaluated`, `skipped`, `baseline_charged`, and for each of `pipeline`, `trusted_alone` and
  `low_cost_alone` the `correct` count, `accuracy` (over evaluated items) and `model_cost_usd`. The
  pipeline also has `charged`, `fee` and counts of `agreed`, `resolved`, `no_answer`.
- `rows`: per item the SHA-256 and length of the prompt (not the prompt), the canonical `expected`,
  the `task_class` used, the pipeline's `status`, `answer`, `correct`, the models it asked, `charged`,
  `receipt_id`, `baseline_charged`, and what the trusted model alone and the one low-cost model alone
  answered and cost.

An answer is correct when its canonical form equals the canonical form of `expected` exactly (SPEC
section 1); no answer counts as wrong. `low_cost_alone` is one fixed model (`VW_BASELINE_LOW_COST_MODEL`,
default the first of the pool), not a model picked after seeing the results.

With a key, every item is a normal billed job, and the key must hold the worst case for the whole
upload before it starts (402 `insufficient_credit` otherwise): each item's job budget plus, in live
mode, the most its two baseline calls can be billed at. The two single-model baselines share calls
with the job. In live mode a baseline call the job did not itself need is extra model spend and is
billed to the key at model cost plus `VW_BASELINE_MARGIN_BPS`, as its own ledger debit
(`baseline:<evaluation id>:<item>`) and as `baseline_charged` in the result. In recorded mode
baseline calls cost nothing and are free.

Without a key, every answerable item uses one of the address's trial runs. The upload is refused up
front (429 `trial_limit_reached`, with `runs_left` and `runs_needed`) if the address has too few left,
and is limited to `VW_TRIAL_EVAL_MAX_ITEMS` items (422 `bad_item_count`). Every item's model cost
counts against the shared trial budget; items that no longer fit are returned as `skipped` with a
`skip_reason`. Items the service cannot answer are skipped too, and the upload is refused (422) only
if none can be answered. An evaluation started with a key can only be
read with that key; one started without is readable by anyone who has its id.

### GET /v1/receipts/{id}

The stored record of one job: `status`, canonical `answer` and `answer_hash`, each asked provider's
`canonical_answer`, `matched_final`, `charged` and `paid`, plus `budget`, `charged`, `fee`, `refund`,
`model_cost_usd`, `spec_hash` (keccak256 of the prompt) and `prompt_chars`. The prompt is not stored.
Receipts of keyed jobs need that key (404 otherwise); trial receipts are readable by id.

```
curl -s http://127.0.0.1:8000/v1/receipts/rcpt_... -H "Authorization: Bearer $VW_KEY"
```

### GET /v1/account

```
curl -s http://127.0.0.1:8000/v1/account -H "Authorization: Bearer $VW_KEY"
{"key_id":1,"label":"demo","created_at":1797354324,"balance":4959600,"balance_usd":"4.959600","unit":"micro-dollars (1 USD = 1000000)","usage":{"answers":2,"by_status":{"agreed":2,"resolved":0,"no_answer":0},"credited_total":5000000,"charged_total":40400}}
```

## Configuration

Read once from the environment the process is started with. The service reads no `.env` file and never
writes to the environment.

| Variable | Default | Meaning |
|---|---|---|
| `VW_MODE` | `recorded` | `recorded` or `live`. Live must be asked for explicitly |
| `VW_DB_PATH` | `vw_service.sqlite3` | SQLite file, used when no database URL is given |
| `VW_DATABASE_URL`, else `DATABASE_URL` | none | `postgres://`, `postgresql://` or `sqlite:///PATH`. Holds a password: it is never logged |
| `AGENT_ECONOMY_DIR` | sibling `agent-economy` | read by `vw_client.replay`: where the recorded calls live |
| `VW_RECORDED_LOW_COST_MODELS` | the client replay's pool of five | recorded mode: comma-separated recorded model names forming the low-cost pool |
| `VW_TASK_CLASSES` | `default,arith,string,trace` | the task classes callers may name; the first is the default. This is the whole registry |
| `VW_PAIRING` | `agreement` | `agreement` (pairing by expected agreement) or `spec` (SPEC v0.1: random pair of the top three) |
| `VW_PAIR_EXPLORE_BPS` | `500` | share of jobs given to a random pair, in basis points. Agreement pairing refuses to start with 0 |
| `VW_TRAIN_JOBS_PER_KEY_PER_CLASS_PER_DAY` | `200` | how many of one key's jobs per task class per UTC day count towards the selection statistics |
| `VW_TRAIN_KEY_SHARE_BPS` | `2500` | the most one key may supply of the evidence for a pair or provider, once enough keys have contributed |
| `VW_TRAIN_SHARE_MIN_KEYS` | `4` | how many contributing keys it takes for the share limit to apply |
| `VW_TRAIN_FEW_KEYS_JOBS_PER_KEY` | `50` | below that many keys: the most jobs one key counts for, per pair and per provider, within the window |
| `VW_TRAIN_WINDOW_DAYS` | `30` | rolling window in UTC days; older evidence does not count and is deleted |
| `VW_TRAIN_JOBS_PER_KEY_PER_CLASS_PER_WINDOW` | `1000` | how many of one key's jobs per task class count within the window |
| `VW_PAIR_MIN_JOBS` | `3` | jobs a provider gets in a class before the rule starts exploiting |
| `VW_PAIR_PRIOR_WEIGHT` | `8` | how many jobs of pair history the individual pass rates count for |
| `VW_BASELINE_LOW_COST_MODEL` | first of the pool | the model used for "one low-cost model alone" in evaluations |
| `VW_PRICE_LOW_COST_MICRO` | `10000` | PLACEHOLDER price per accepted low-cost answer, micro-dollars |
| `VW_PRICE_TRUSTED_MICRO` | `100000` | PLACEHOLDER price when the trusted provider settles a job |
| `VW_FEE_BPS` | `200` | PLACEHOLDER total fee in basis points, split evenly between caller and provider (0..2000) |
| `VW_TRIAL_RUNS_PER_IP_PER_DAY` | `5` | unkeyed runs per address per UTC day |
| `VW_TRIAL_DAILY_SPEND_CAP_USD` | `1.00` | real model cost all unkeyed use may reach per UTC day |
| `VW_MAX_PROMPT_CHARS` | `4000` | prompt length cap |
| `VW_MAX_BODY_BYTES` | `524288` | request body cap |
| `VW_EVAL_MAX_ITEMS` | `50` | items per evaluation upload with a key |
| `VW_TRIAL_EVAL_MAX_ITEMS` | `5` | items per evaluation upload without a key (each item is one trial run) |
| `VW_BASELINE_MARGIN_BPS` | `2000` | PLACEHOLDER margin on billed baseline calls in keyed live evaluations |
| `VW_RATE_PER_KEY_PER_MINUTE` | `120` | fixed one-minute window per key |
| `VW_RATE_PER_IP_PER_MINUTE` | `60` | fixed one-minute window per address, all `/v1` routes |
| `VW_CORS_ORIGINS` | none | comma-separated origins allowed to call from a browser |
| `VW_BEHIND_PROXY` | off | trust `X-Forwarded-For`; only set when a proxy you run always sets it |
| `VW_TRUSTED_PROXY_HOPS` | `1` | how many proxies append to `X-Forwarded-For`; the address that many from the right is used |

Live mode only (`VW_MODE=live`). The service refuses to start if `VW_LIVE_DAILY_SPEND_CAP_USD`,
`VW_LIVE_KEY_DAILY_SPEND_CAP_USD` or any other variable without a default is missing.

| Variable | Default | Meaning |
|---|---|---|
| `VW_LIVE_DAILY_SPEND_CAP_USD` | none, required | upstream spend allowed per UTC day, all callers together |
| `VW_LIVE_KEY_DAILY_SPEND_CAP_USD` | none, required | upstream spend allowed per UTC day for one API key |
| `VW_LIVE_REQUEST_SPEND_CAP_USD` | `0.05` | upstream spend allowed for one prompt |
| `VW_LIVE_BASE_URL` | required | OpenAI-compatible base URL (https; http only for loopback) |
| `VW_LIVE_API_KEY` | required | upstream key |
| `VW_LIVE_LOW_COST_MODELS` | required | comma-separated, at least two |
| `VW_LIVE_TRUSTED_MODEL` | required | must not be in the low-cost list |
| `VW_LIVE_LOW_COST_USD_PER_MTOK_IN` / `_OUT` | required | low-cost model price per million tokens |
| `VW_LIVE_TRUSTED_USD_PER_MTOK_IN` / `_OUT` | required | trusted model price per million tokens |
| `VW_LIVE_MAX_TOKENS` | `1024` | output allowance per call |

Before each live call its worst case is bounded from above (prompt bytes counted as tokens plus the
whole output allowance) and the call is refused if that could pass the per-prompt cap, the calling
key's daily cap or the daily cap for everyone. Afterwards the cost from
the reported token usage is booked; if usage is missing or the call failed after it was sent, the worst
case is booked.

## Security

- Task classes are an operator allowlist; callers cannot create shared state by naming new ones.
- Unkeyed use is bounded per address (one trial run per job or evaluation item) and by a shared daily
  budget of real model cost. Addresses come from `X-Forwarded-For` only when `VW_BEHIND_PROXY` is set.
- In live mode every call is checked against a per-prompt cap, the calling key's daily cap and the
  daily cap for everyone before it is sent, and keyed evaluations pay for their extra baseline calls.
- Provider selection reads shared statistics (pair agreement and provider pass counts per task class).
  What may write to them is restricted, because whoever writes steers which providers everyone gets:
  - `/v1/try`, unkeyed evaluations and keyed evaluations are selected for from the statistics but
    never add to them. Evaluations are excluded even with a key because the caller supplies both the
    prompts and the expected answers.
  - Only `/v1/answers` jobs that were charged and ended agreed or resolved add to them. A job that
    got no answer, or in which a spend cap stopped a call, teaches nothing.
  - Each key's contribution is kept on its own rows in the database, one per UTC day. A key stops
    counting after `VW_TRAIN_JOBS_PER_KEY_PER_CLASS_PER_DAY` jobs in a class in a day and after
    `VW_TRAIN_JOBS_PER_KEY_PER_CLASS_PER_WINDOW` within the window (it is still served and billed).
  - Evidence older than `VW_TRAIN_WINDOW_DAYS` days does not count and is deleted, so a key cannot
    build up influence by waiting, and a past mistake ages out.
  - When at least `VW_TRAIN_SHARE_MIN_KEYS` keys have contributed evidence for a pair or a provider,
    each key's part is cut down until none supplies more than `VW_TRAIN_KEY_SHARE_BPS` of what is
    counted. With fewer keys, each key counts for at most `VW_TRAIN_FEW_KEYS_JOBS_PER_KEY` jobs per
    pair and per provider.
  - Revoking a key removes its evidence from the statistics at the next job. The rows are kept.
  - Exploration cannot be switched off in agreement mode, so a wrong estimate keeps being retested.
- What remains:
  - With fewer than four contributing keys a single key is still a large part of the evidence, just a
    bounded one: 50 jobs per pair and per provider. With one customer, that customer is all of it.
  - When a fourth key first contributes to a pair, the share rule takes over and every key is cut to
    about the smallest contribution, so the counted evidence can drop sharply (three keys at 50 jobs
    and a fourth at 1 count as 4 jobs). Selection then leans on the prior until the small keys catch
    up. It costs money, not correctness, and any key holder can cause it.
  - One person with several keys is several keys. Keys come from the operator, which is the only
    defence here; there is no check that keys belong to different people.
  - The on-chain version of this problem is not solved here: anyone can pay to open jobs that shape
    the public reputation records. There it is bounded by the fee an attacker pays per job, and it is
    analysed elsewhere.
  - Pairing by agreement rewards two providers that always return the same answer. Here the
    "providers" are model names in one process, so nothing can exploit it; nothing here would detect it.

## What is real and what is a placeholder

Real:

- The job logic and money rules: `vw_client.run_job` on `MemoryBackend`, unchanged.
- Recorded mode's answers and `model_cost_usd`: actual outputs and actual per-call cost of the models in
  the agent-economy experiment (180 synthetic tasks of three types). Nothing is generated at request time.
- Keys (only the SHA-256 is stored), the credit ledger with a balance that cannot go below zero,
  receipts, the trial limits, rate limits and the size limits.

Placeholder:

- Prices and the fee. `VW_PRICE_*` and `VW_FEE_BPS` are made-up numbers; with the defaults a job costs
  0.0202 USD on agreement and 0.1010 to 0.1111 USD when the trusted model settles it, far above the
  model cost. Do not read margins off them.
- Payments. `payments.py` defines `PaymentProvider` and one implementation, `ManualPayments`, which is
  what `admin add-credit` uses. There is no checkout and no payment processor.
- Signup. Keys come from the admin CLI.
- "Providers" are model names inside one process, not independent parties. Commit and reveal happen
  inside the in-memory backend; nothing is on a chain.
- Live mode. Implemented and tested against a mocked HTTP transport only. It has never made a real call.

## Not done

- No checkout, no self-serve signup, no refunds, no invoices, no key rotation beyond `revoke-key`.
- Recorded mode answers 180 fixed prompts and nothing else.
- The pairing rule's parameters were chosen on the same 180 synthetic tasks they are measured on.
  Selection statistics are read from the database and recomputed for every job, which is fine at this
  size and would need caching at volume.
- One process only. The backend and job ids live in memory and are lost on restart (selection
  statistics, credit and receipts are in the database and are not);
  the memory backend keeps every job for the life of the process. All jobs run one at a time behind a
  lock, so live mode would be slow under load. Credit is checked and debited under that lock; two
  processes on one database could overdraw the hold check (never the balance itself).
- Evaluations run in the request worker's background queue, not a durable job queue. A restart marks
  unfinished ones as failed. Items already billed stay billed.
- Live mode: no retries, no streaming, no timeouts beyond the HTTP client's, one upstream endpoint for all
  models, one price for all low-cost models. A job that ends with no answer is free to the caller but
  still cost the operator its model calls; the per-key and daily caps bound that, nothing bills it.
  Unkeyed evaluations in live mode make the baseline calls unbilled, bounded by the trial limits.
- The key holder must have the full budget (all three providers) in credit even though no job can charge
  that much; an evaluation needs that for every item at once. Nothing is held: the check and every
  debit run under the one process lock.
- No prompt encryption. Prompts are held in memory for the request and not stored or logged, but in
  live mode they go to the upstream provider in the clear.
- Rate limiting is a fixed window in the database with one write per request. Addresses are stored as SHA-256
  hashes, which is weak protection for IPv4.
- Answers are compared exactly after canonicalisation: `6997.` and `6997` are different answers.
- No audit sampling, no batched lane, no chain backend, no metrics endpoint, no schema migrations, no
  connection pool, no external review. The image has been built and run locally only; it has not been
  deployed anywhere.

## Licence

GPL-3.0-only; see `../LICENSE`.
