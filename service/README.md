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

For opt-in prepaid workflows see [Capped agent steps](AGENT_RUNS.md).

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
uv run ruff check . && uv run mypy --strict src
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

`../deploy/README.md` lists every variable and what a mainnet launch must set; `../deploy/aws/` is a Terraform
module for one always-on instance on AWS (ECS Fargate, RDS PostgreSQL, keys in KMS).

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
half unless `VW_TEST_POSTGRES_URL` names a local server. Tables are created at startup. Columns added to
the market tables after their first release are listed in `market_store.MIGRATIONS` and added at startup to a
database that lacks them (`ALTER TABLE .. ADD COLUMN`, each probed and added in its own transaction, tested
on both engines); nothing else is migrated. On Postgres the service keeps one connection, reopens it if the server drops it, and takes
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
`"trial": {"runs_left_this_month": N, "runs_left_today": N}` (`runs_left_today` is the old name of the
same number). `charged` is what a key would have been charged; nobody is.

A trial asks at most `VW_MARKET_TRIAL_FANOUT` (5) low-cost providers at once and goes on with the first two
answers that make a pair: the lowest bids from different vendors and operators, and one other provider at random, so that
every approved provider is asked in the end. A provider that has not quoted a price within three seconds is
left out of the job, trial or paid.

Limits: 5 runs per address per UTC calendar month (429 `trial_limit_reached`), a shared daily budget of real model
cost across all unkeyed use (429 `trial_budget_exhausted`, "the shared trial budget for today is used
up"), and the prompt length cap (422 `prompt_too_long`). A prompt the service cannot answer does not
use up a run.

```
curl -s -X POST http://127.0.0.1:8000/v1/try -H 'Content-Type: application/json' -d @prompt.json
{"answer":"6997","status":"resolved","providers":[{"name":"google-gemma-3-27b-it","role":"low_cost","answered":true,"matched_final":false},{"name":"openai-gpt-6-luna","role":"low_cost","answered":true,"matched_final":false},{"name":"claude-sonnet-5-5","role":"trusted","answered":true,"matched_final":true}],"charged":101000,"fee":2000,"receipt_id":"rcpt_...","model_cost_usd":0.004371,"baseline":{"trusted_model_cost_usd":0.003784},"billed":false,"trial":{"runs_left_this_month":4,"runs_left_today":4}}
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

### Limiting who may bid (market mode)

`providers` on `POST /v1/answers` and `/v1/jobs` limits who may bid for the job:

```json
{"prompt": "...", "providers": {"size": ["medium"], "vendors": ["openai", "meta"], "privacy": "no_retention"}}
```

| Field | Limits | Meaning |
|---|---|---|
| `size` | the first two models | `small`, `medium` or `large` |
| `vendors` | the first two models | who made the model |
| `operators` | the first two models | who runs it, as `GET /v1/providers` names them |
| `direct` | the first two models | only operators that joined with their own key |
| `privacy` | every model that may see the prompt, judges included | `no_retention` (written terms) or `attested` (proof from the hardware) |

With or without limits, the first two answers come from two operators as well as two vendors: whoever runs both
models could make both answers the same. Operators are told apart by the name they registered. The same name rules a
pair out; different names do not prove separate control.

A provider outside the limits is not asked for a bid and never sees the prompt. Limits that leave no two
models from different vendors, run by different operators, or no trusted provider that meets `privacy`, are refused with 422 before
anything is charged. Free trials and trial credit cannot choose providers, and on a job billed at a flat price
the first two bids, the flat fee and the settlement gas together may not exceed that price. Jobs with limits do not train provider selection. The operator sets `size` and `privacy` with `admin set-provider` after checking; a
provider without a label does not match a limit on it, and a changed registration loses both labels.

### Evidence: what was checked (market mode)

`status`, `decided_by` and `matched_final` say which models agreed and who was paid. They do not say the
answer is right. `evidence`, on the answer and its receipt, lists what was checked separately. A request may
state rules on `POST /v1/answers` or `/v1/try`:

```json
{"prompt": "How many cases? ...", "checks": {"minimum": 1, "maximum": 500, "whole": true}}
```

`one_of` lists the allowed answers; `minimum`, `maximum` and `whole` describe a number. Each finding has the
`property`, the `result` (`passed`, `failed`, `unknown`), the `rule` with its `version` and `rule_hash`, and
its `source`. `correctness` is always listed as `unknown`: a rule covers its own property and nothing else.
Findings are a record. A failed rule does not change the answer, the charge, who is paid or any statistic.

### Slow answers: 202 and GET /v1/answers/{id}

`POST /v1/answers` and `POST /v1/try` wait for their job at most `VW_ANSWER_WAIT_SECONDS` (default 25,
at most 29), because a gateway in front of the service cuts every request off at 30 seconds (AWS API
Gateway). An escalated job can take longer: the low-cost pair, then the mid and the trusted provider, each
call allowed up to the provider timeout. A job that finishes in time is answered exactly as above. One that
does not is answered `202` and keeps running:

```
{"id":"ans_...","status":"pending","poll_url":"/v1/answers/ans_...","retry_after":2}
```

with `Location` and `Retry-After` headers. `GET /v1/answers/{id}` returns the same `202` while the job runs,
then the status code and body the request would have returned (an error included). It takes the same
authorization as the request: a job sent with an API key is shown only to a key of the same account
(`404 not_found` otherwise); a job sent without one (a trial run, a caller-signed or an MPP-paid job) to
whoever has its id, which is given only to the sender. Results are kept for a day after the job finished.
An MPP-paid job's `202` carries the `Payment-Receipt` header and the `payment`, whose status says whether
it was delivered or a refund is owed once the job ends.

Billing is unchanged: the price is held when the job starts, kept only when the job completes with an
answer and given back otherwise, in the same transaction that stores the result, so a job is charged once
however often it is polled. A job whose process stops (a restart, a crash) is marked failed by the next
process within about two minutes, its hold given back (trial credit as trial credit), and polling it
returns `503 job_interrupted`; if the old job finishes after that, nothing is charged for it.
`vw_client.Impolite.answer()` follows a `202` by polling, up to `answer_timeout` seconds in all (default
600), and returns the answer as before.

### Sending a request again: Idempotency-Key

A response can be lost after the job was done. Send `POST /v1/answers` with an `Idempotency-Key` header (1 to 200
printable characters, new for every job) and send the same key again after a timeout or a dropped connection: it is
one job, charged once. The repeat gets `202` while the job runs and its stored result after that, with
`Idempotency-Replayed: true`. This holds for requests with an API key; a caller-signed job has its nonce and an
MPP-paid one its payment, and the header is ignored there.

- A key belongs to the account. The same key with a different body is refused (`422 idempotency_key_reused`).
- A result, `no_answer` included, is replayed for a day after the job finished. After that the key starts a new job.
- A job that ended in an error (`job_interrupted`, for one) was not charged and frees its key, so the same request
  sent again runs again. `409 request_in_progress` means the same: send it again.

`vw_client.Impolite.answer()` does this by itself: it sends one key per call and repeats a request whose response did
not arrive. Pass `idempotency_key` to keep the key across a restart of your own process.

The price is held in the same transaction that writes the job, for answers and shadow jobs, so a process that stops at
any point leaves either both or neither. `python -m vw_service.admin unresolved-holds` lists holds older than an hour
that were neither kept nor given back and that no open job accounts for. It reads only.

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

### POST /v1/chat/completions and GET /v1/models (market mode, `VW_CHAT=1`)

One turn of a conversation, tool calls included, in the shape of an OpenAI chat completion, so that a program
that drives an agent can be pointed here by its base URL and an account key:

```
curl -s http://127.0.0.1:8000/v1/chat/completions -H "Authorization: Bearer $VW_KEY" -H 'content-type: application/json' \
  -d '{"model":"auto","messages":[{"role":"user","content":"What is next?"}],"max_tokens":300}'
```

- `model` is `auto` (the cheapest provider that can take the turn), a size (`small`, `medium`, `large`) or one id from
  `GET /v1/models`. Where several operators serve one model, the cheapest standing bid gets the turn; when it fails,
  the next is asked (`VW_CHAT_ATTEMPTS`, default 3).
- Passed on to the model: `messages`, `tools`, `tool_choice`, `parallel_tool_calls`, `max_tokens` or
  `max_completion_tokens`, `temperature`, `top_p`, `stop`, `response_format`, `presence_penalty`,
  `frequency_penalty`, `seed`. Anything else is dropped. One choice per turn.
- Text only: a message's content is a string or parts of type `text`. `max_tokens` is at least 16. A value a model's
  service would refuse (a malformed tool, a temperature out of range) is refused here first, `400 bad_request`.
- `stream: true` answers with server-sent events. The turn is produced whole and then sent as events: the text in one
  piece, each tool call whole. A comment line is sent every 10 seconds while the model works.
- The reply carries `usage` and an `impolite` object: the provider, its price, the fee and what was charged.

**What a turn costs.** The provider's price (what the model call cost it, and its margin) plus the service's fee
(`VW_CHAT_FEE_BPS`, default 2%). The most a provider may be paid for one turn is `VW_CHAT_MAX_TURN_USD` (default 0.05);
that and the fee are held before the turn and the difference comes back after it. A provider refuses a turn that
would cost more before it pays for the model (`402 turn_over_limit`). A turn that fails, or that no provider finishes
within `VW_CHAT_TURN_SECONDS` (default 27; `504 turn_timeout`), is not charged. Trial credit is spent first.

**What it is not.** A chat turn is not a job: one provider answers and nothing is compared, so the settlement
contract settles none of it. It is paid from account credit in this service's ledger, and only providers the
operator runs are offered chat turns. `GET /v1/info` says the same under `chat`. No message, tool or reply is stored
or logged: `chat_turns` holds ids, token counts and amounts.

A request body may be up to `VW_CHAT_MAX_BODY_BYTES` (default 2 MiB). Turns are limited per account: 60 a minute
(`VW_CHAT_PER_KEY_PER_MINUTE`), 4 running at once (`VW_CHAT_CONCURRENT_PER_KEY`), and 10 an hour that time out or come
back empty after the model was paid (`VW_CHAT_FAILED_PER_KEY_PER_HOUR`; `429 too_many_failed_turns`). Such a turn
costs its provider money and the account none, and it is not offered to a second provider.

A provider pays for chat turns through a connection of its own, by charge, under a ceiling of its own
(`limits.chat_daily_cap` in the lineup), and with a breaker of its own. So a long turn keeps no job waiting, chat
cannot spend what jobs are paid from, and a conversation that a model's service rejects cannot stop that service
for jobs.

### GET /v1/account

```
curl -s http://127.0.0.1:8000/v1/account -H "Authorization: Bearer $VW_KEY"
{"key_id":1,"label":"demo","created_at":1797354324,"balance":4959600,"balance_usd":"4.959600","unit":"micro-dollars (1 USD = 1000000)","usage":{"answers":2,"by_status":{"agreed":2,"resolved":0,"no_answer":0},"credited_total":5000000,"charged_total":40400}}
```

## Accounts, sessions and keys

Self-service signup needs a mailer (`VW_MAILER=ses` or `http`, or `log` in development); with none configured
(the default) signup and sign-in are off (`404 signup_off`) and keys come from the admin CLI. There are no
passwords.

| Request | Auth | What it does |
|---|---|---|
| `POST /v1/signup` `{"email"}` | none | Sends a verification link. `202` whether or not the address has an account. `422 bad_email`, `422 email_not_accepted` (disposable domain), `429 signup_limit_reached` (per address per UTC day), `503 mail_unavailable` |
| `GET /v1/signup/verify?token=` | none | The page the link opens without a frontend; it consumes nothing |
| `POST /v1/signup/verify` `{"token"}` | none | Consumes the link once: creates the account (or adds a key to the account of that exact address), returns the API key once, grants the trial credit if due (`trial`: `granted`, `already_used`, `not_eligible`, `paused_today`, `off`; `trial_reason` says why when not obvious) and, for a browser request from an allowed origin, starts a session (cookie and `csrf_token`). `410 link_invalid_or_expired`, `403 cross_site_request` |
| `POST /v1/session/link` `{"email"}` | none | Sends a sign-in link, to the address the account was verified with, when that exact address has an account; the same `202` either way |
| `POST /v1/session` `{"token"}` | none | Exchanges the sign-in token (once, before it expires) for a session; only from an allowed origin (`403 cross_site_request`) |
| `GET /v1/session` | session | The session's account, expiry and `csrf_token` |
| `DELETE /v1/session` | session | Logout: ends the session server-side and clears the cookie |
| `GET /v1/keys`, `POST /v1/keys` `{"label"}`, `DELETE /v1/keys/{id}` | key or session | The account's keys; a new key is shown once; the last active key cannot be revoked (`409 last_key`); at most `VW_KEYS_PER_ACCOUNT` active keys. Operator-made keys belong to no account (`409 no_account`) |
| `GET /v1/ledger` | key or session | The account's credit ledger, newest first; grants carry `funding` `trial` or `paid` |
| `GET /v1/account` | key or session | Balance, usage, `credit` (`trial`, `paid`, `granted` by kind) and the posted per-job prices |

An account is identified by its exact address with only the domain lower-cased; verification and sign-in
look accounts up that way, and sign-in links go to the stored address of the account, never to the one in
the request. Trial credit (`VW_TRIAL_CREDIT_USD`) is granted once per person: for that check only, an
address is normalised (lower case, `+tag` removed) and stored as a SHA-256 hash. Verifying a different
exact address that normalises to an existing account's never logs into or adds a key to that account: it
creates a separate account with no trial (`trial: "not_eligible"`). The address itself is kept, sealed
with the data key when `VW_BENCHMARK_DATA_KEY` is set, for sign-in links and credit notices. The trial is limited by a
global total granted per UTC day (`VW_TRIAL_CREDIT_DAILY_GRANT_USD`; past it the account is created with
`paused_today` and verifying again on a later day grants it) and a global total of trial credit spent per
UTC day (`VW_TRIAL_CREDIT_DAILY_SPEND_USD`; past it a job that paid credit cannot cover is
`429 trial_credit_paused`). `VW_TRIAL_CREDIT_TOTAL_SPEND_USD`, when set, caps the trial credit all accounts
together may spend over the deployment's whole life; past it a job that paid credit cannot cover is
`402 trial_credit_ended`, shadow jobs included, and paid credit keeps working. Both caps count a job's price
from the moment it is held until it is given back, so jobs running at the same time cannot pass them, and a
job with no answer does not count. Verification links expire after `VW_SIGNUP_LINK_SECONDS`. Disposable domains
come from a packaged list or the file named by `VW_SIGNUP_DENYLIST_FILE` (one domain per line, subdomains
included). All keys of an account share one balance; trial credit is spent before paid credit.

**Sessions.** A session is a random id in the cookie `vw_session` (HttpOnly, Secure, SameSite=Lax, Path=/);
only its SHA-256 is stored, with the account, the expiry (`VW_SESSION_SECONDS`) and a CSRF token. A
session authenticates the account endpoints above, `GET /v1/dashboard`, the benchmark endpoints and the
shadow result endpoints (`GET /v1/shadow`, `GET /v1/shadow/{id}`, `POST /v1/shadow/{id}/label`,
`DELETE /v1/shadow/{id}`). The job endpoints (`POST /v1/answers`, `POST /v1/shadow`) take an API key only.
A session cookie is set only for a request whose `Origin` (else `Referer`) is the service's own origin or in
`VW_CORS_ORIGINS`, and never when `Sec-Fetch-Site` is `cross-site`; a cross-site verification, sign-in or
dashboard login is refused with `403 cross_site_request` before its link is used (login CSRF). A
verification without any browser origin (a script) gets its key and no cookie. A cookie-authenticated
`POST` or `DELETE` must send `X-CSRF-Token` equal to the session's token
(`403 csrf_token_missing`), and its `Origin`, when sent, must be in `VW_CORS_ORIGINS` or be the service's
own (`VW_PUBLIC_URL`, `VW_FRONTEND_URL`) (`403 origin_not_allowed`). CORS answers only the origins in
`VW_CORS_ORIGINS`, with credentials allowed for those and no others. With `VW_FRONTEND_URL` set, the links
in emails open `{VW_FRONTEND_URL}/verify?token=` and `{VW_FRONTEND_URL}/signin?token=`.

**Google and GitHub.** `GET /v1/session/google` and `GET /v1/session/github` send a browser to sign in there; the
provider returns it to `{VW_PUBLIC_URL}/v1/session/{provider}/callback`, the address to register with the provider.
Only an address the provider says is verified is accepted. The first sign-in links the provider's user id to the
account with exactly that address, or creates one with the same limits, denylist and trial as an emailed signup;
after that the id alone decides, whatever the address becomes. The attempt (state and PKCE verifier) lives in a
ten-minute cookie, and the provider's access token is dropped after the one lookup. An account made this way
starts with no usable key: its owner makes one with `POST /v1/keys`. A sign-in that fails returns to
`{VW_FRONTEND_URL}/signin?problem=` with a code.

**Mail.** `VW_MAILER=ses` sends through Amazon SES (API v2) with credentials from boto3's default chain, from `VW_MAIL_FROM` (an address on a domain verified in SES), with an optional `VW_MAIL_REPLY_TO`; `VW_SES_REGION` picks the SES region. `VW_MAILER=http` POSTs `{"from","to","subject","text"}` with `Authorization: Bearer` (the key read
from the variable named by `VW_MAIL_API_KEY_ENV`, default `VW_MAIL_API_KEY`) to `VW_MAIL_API_URL`. The log
mailer writes links to the log and the service refuses to start with it unless `VW_DEV_MODE=1`. Outside it,
no link or token is logged, only the message kind; addresses are never logged.

## Per-job billing (`VW_BILLING=per_job`)

Every completed job debits one price per task class (`VW_JOB_PRICES`, `class=usd,...`, else
`VW_JOB_PRICE_USD`); shadow jobs use `VW_SHADOW_PRICE_USD` when it is set. The price is held before the
job runs and given back in full when the job ends with no answer or fails, or when the settlement contract
rejects its settlement. `402 credit_exhausted` names the price, the balance and how to add credit
(`VW_TOPUP_INSTRUCTIONS`). The customer's answer and receipt show `charged`, `price` and `pricing:
"per_job"`, not the execution cost.

Beside each price the service records the execution cost of the job in `job_costs`: the model spend of
every attempt (in market mode the MPP payments the providers reported for the job), the contract's fees,
the gas estimate (`VW_GAS_ESTIMATE_USD_PER_JOB`), the rung that decided and, in market mode, the
settlement job key. A job whose cost is above its price still completes and is flagged. In market mode
every billed answer and shadow job is a custodial market job like any other (the caller account signs it,
the providers answer, the relayer settles it).

One email when the balance first falls below `VW_LOW_BALANCE_BPS` of the last grant and one when it can no
longer pay the cheapest job; a new grant starts both over. Paid credit is added by the operator:

```
python -m vw_service.admin add-credit --account-id N --usd 25     # a paid ledger entry
python -m vw_service.admin list-accounts
python -m vw_service.admin billing-report --days 30             # price, cost, margin, over-price jobs, settlements
python -m vw_service.admin dashboard --account-id N --days 30   # the customer's dashboard with the execution cost
```

`VW_BILLING=contract` keeps the earlier behaviour: the caller is charged what the job charged.

## Shadow jobs (`/v1/shadow`)

| Request | Auth | What it does |
|---|---|---|
| `POST /v1/shadow` | key | `{"task", "their_answer", "their_cost_usd"?, "task_class"?, "id"?}`. Answers `202` at once; the checked job runs in the background (`VW_SHADOW_WORKERS` at a time) and is billed when it completes. `429 shadow_queue_full` past `VW_SHADOW_QUEUE_MAX` unfinished jobs, nothing charged; `409 duplicate_id`; `503 shadow_storage_off` without a data key |
| `GET /v1/shadow?days=30` | key or session | The account's shadow jobs, newest first |
| `GET /v1/shadow/{id}` | key or session | By the service's id or your `id`: status, `agree`, `decided_by`, both answers, `price`, `receipt_id`, `settlement_ref`, the label |
| `POST /v1/shadow/{id}/label` `{"label"}` | key or session | The reviewed correct answer; both sides are scored against it (`409 not_finished`, `409 content_removed`) |
| `DELETE /v1/shadow/{id}` | key or session | Removes the task, the answers and the label now; the counts stay |

The task, the answers and the label are sealed at rest with the data key (`VW_BENCHMARK_DATA_KEY`) and
removed after `VW_SHADOW_RETENTION_DAYS`. Log lines carry ids and counts only. A restart fails the jobs it
interrupted and gives their holds back (the trial part as trial credit), except a job already billed as
completed.

## Dashboard

`GET /v1/dashboard?days=7|30` (key or session) returns, for the account: jobs and shadow jobs; the
customer's reported cost against our price over the same shadow jobs, and the savings; the agreement
rate; which rung decided, by share; accuracy against labels for both sides with 95% Wilson intervals and
the sample size (no rate without labels, and a note below 30 labels); the most recent changed answers;
and the balance split into trial and paid with the burn rate. `GET /dashboard` is a minimal server-rendered
page of the same numbers (no script, no external assets) for a key sent as a header or a session, else a
login form: posting an account key from that page starts a session and redirects to the page. No key is
ever written into a page.

## Benchmarks (`POST /v1/benchmarks`)

Free by default (`VW_BENCHMARK_PRICE_USD=0`): each account gets `VW_BENCHMARK_FREE_RUNS_PER_ACCOUNT` (3)
runs across all its keys (then `402 free_benchmarks_used`), and all free runs together may spend
`VW_BENCHMARK_FREE_DAILY_USD` per UTC day, a run under way counting with its whole budget; past it a new
run is refused with `429 free_benchmark_capacity` and a `Retry-After` to the next UTC day (runs already
accepted finish). A run counts at its whole budget until it has actually stopped, then at what it spent,
which is recorded whatever its final status; deleting a running benchmark cancels it at the next example. A
free run that failed without spending anything does not use up one of the account's runs; one that spent
does. A run interrupted by a restart counts at its whole budget. `GET /v1/benchmarks` lists the account's runs without their reports. With a nonzero
price there are two ways to pay for one. With an API key, the operator marks the benchmark paid
(`admin mark-benchmark-paid`, for buyers who pay by invoice or card outside the system). With
`VW_MPP_RECIPIENT` set, no key is needed: the request answers `402` with an MPP `charge` challenge for `VW_BENCHMARK_PRICE_USD`, and
a paid request is accepted with `paid` set, an `access_token` for that one benchmark, and a `Payment-Receipt`.
The request is validated in full before the challenge, so nobody pays for a body that would be refused. See
"Paying with a stock MPP client".

The fixed-price benchmark, run by the service: up to 100 reviewed examples through the arms of
`vw_client.benchmark` (see `../client/README.md`, "The benchmark"), within an inference budget, with the
three reports. Available in every mode once `VW_BENCHMARK_CONFIG` names a benchmark configuration file
(models, arms, posted prices). Models are bought over MPP by default (`kind: "mpp"`, configured like a wrapped
provider's upstream access, paid from the key named by `payer_key_env`) or called at an OpenAI-compatible
endpoint (`kind: "openai"`); each key is read from the variable the file names.
Without it the endpoints answer `501 benchmarks_off`.

| Request | What it does |
|---|---|
| `POST /v1/benchmarks` (API key) | Body: `task` (`instruction`, `field`, `answer_format`, `rule`, `tolerance` or `catalog`), `examples` (`id`, `input`, `label`, optional `current`, `severity`, `exclude`), optional `budget_usd` and `current_cost_usd_per_call`. Returns `202` with an id; the run happens in the background |
| `GET /v1/benchmarks/{id}` (the same key) | Status, progress, `paid`, and once done the report as JSON. `?format=markdown` and `?format=html` return the two pages |
| `DELETE /v1/benchmarks/{id}` (the same key) | Removes the report now; a run under way is abandoned and stores nothing |

Limits, checked before anything runs: at most `VW_BENCHMARK_MAX_EXAMPLES` examples (100, the most the
library runs; more is `422 bad_example_count`, not a silent cut), `budget_usd` at most
`VW_BENCHMARK_MAX_BUDGET_USD` (5; the default budget of a run), each input at most `VW_MAX_PROMPT_CHARS`
characters, and the whole body within `VW_MAX_BODY_BYTES`. The task may not name a file or carry a regular
expression. The budget is enforced before every model call from the posted prices in the configuration; a
run that reaches it ends with a report marked partial.

**What is kept.** The submitted examples and task are held in memory for the run and never written. The
finished report contains the changed examples, so it is stored sealed (AES-256-GCM, `token_vault.TokenCipher`,
bound to the benchmark's id) under the key in `VW_BENCHMARK_DATA_KEY` (64 hex digits or base64 of 32 bytes).
Without that key the service accepts no benchmark (`503 benchmark_storage_off`, with the reason, and
`available: false` on `/v1/info`): a report is never stored unsealed, and a buyer gets the full report or
nothing. A report is removed `VW_BENCHMARK_RETENTION_DAYS` (30) after the benchmark was created, or at once
by `DELETE`; the row that remains holds counts. Removal does not wait for a reader: expired reports are
removed on a timer (`VW_BENCHMARK_PURGE_SECONDS`, 3600; 0 turns the timer off), when the service starts, and
on every create, read, listing and count; and a read never returns a report past its expiry even if the
removal has not run yet. A run that finishes after its expiry stores no report. Log lines carry the
benchmark id, the key id and counts only. A restart fails the runs it interrupted.

**Payment and counting.** The price (`VW_BENCHMARK_PRICE_USD`, 0) is published on `/v1/info` under
`benchmark`, with the limits, the retention terms, the counts, and `contract_terms`: the percentage fee and
the flat fee a benchmark queued now would be costed at (in market mode read from the contract at that moment). Taking payment by card or invoice is not built (payment by MPP is, see the top of this section): the operator
invoices and runs `python -m vw_service.admin mark-benchmark-paid --id bench_...` (`list-benchmarks` shows
them). A key may have `VW_BENCHMARK_UNPAID_PER_KEY` (1) unpaid benchmark within the retention period; the
next one is `402 benchmark_unpaid`, and deleting the report does not change that. Benchmark runs are counted
under the origin `benchmark`, split into unpaid and paid, and are in no job count: a benchmark opens no job
and settles nothing. In market mode the fee terms of the checked arm (`feeBps`, `flatFee`) are read from the
settlement contract when the benchmark is queued; elsewhere they are the `contract` block of the
configuration file.

## Configuration

Read once from the environment the process is started with. The service reads no `.env` file and never
writes to the environment.

| Variable | Default | Meaning |
|---|---|---|
| `VW_MODE` | `recorded` | `recorded`, `live` or `market` (see Market mode). Live and market must be asked for explicitly |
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
| `VW_TRIAL_RUNS_PER_IP_PER_MONTH` | `5` | unkeyed runs per address per UTC calendar month |
| `VW_TRIAL_DAILY_SPEND_CAP_USD` | `1.00` | real model cost all unkeyed use may reach per UTC day |
| `VW_MAX_PROMPT_CHARS` | `4000` | prompt length cap |
| `VW_MAX_BODY_BYTES` | `524288` | request body cap |
| `VW_ANSWER_WAIT_SECONDS` | `25` | how long `POST /v1/answers` and `/v1/try` wait for their job before answering `202` with a URL to poll; above 0 and at most 29 (API Gateway cuts requests off at 30) |
| `VW_EVAL_MAX_ITEMS` | `50` | items per evaluation upload with a key |
| `VW_TRIAL_EVAL_MAX_ITEMS` | `5` | items per evaluation upload without a key (each item is one trial run) |
| `VW_BASELINE_MARGIN_BPS` | `2000` | PLACEHOLDER margin on billed baseline calls in keyed live evaluations |
| `VW_RATE_PER_KEY_PER_MINUTE` | `120` | fixed one-minute window per key |
| `VW_RATE_PER_IP_PER_MINUTE` | `60` | fixed one-minute window per address, all `/v1` routes |
| `VW_CORS_ORIGINS` | none | comma-separated frontend origins allowed to call from a browser, with credentials |
| `VW_BEHIND_PROXY` | off | trust `X-Forwarded-For`; only set when a proxy you run always sets it |
| `VW_TRUSTED_PROXY_HOPS` | `1` | how many proxies append to `X-Forwarded-For`; the address that many from the right is used |
| `VW_CLIENT_IP_HEADER` | off | a header in which the gateway puts the caller's address, for gateways that do not append to `X-Forwarded-For` (AWS HTTP APIs with a private integration). Used before `X-Forwarded-For`. Set it only when the gateway overwrites the header, or a client can choose its own address |
| `VW_DEV_MODE` | off | development only: allows `VW_MAILER=log` |
| `VW_PUBLIC_URL` | `http://127.0.0.1:8000` | the service's own URL: base of links in emails without a frontend, and an allowed origin |
| `VW_FRONTEND_URL` | none | the web frontend's URL: links in emails open it, and it is an allowed origin |
| `VW_SIGNUP` | on | `0` turns signup and sign-in off even with a mailer |
| `VW_MAILER` | `none` | `none` (signup off), `ses`, `http`, or `log` (needs `VW_DEV_MODE=1`) |
| `VW_MAIL_API_URL`, `VW_MAIL_FROM` | none | the email API (for `http`) and the sender (for `http` and `ses`) |
| `VW_MAIL_REPLY_TO`, `VW_SES_REGION` | none | optional Reply-To address; SES region (default: boto3's) |
| `VW_MAIL_API_KEY_ENV` | `VW_MAIL_API_KEY` | the variable that holds the email API key |
| `VW_GOOGLE_CLIENT_ID`, `VW_GOOGLE_CLIENT_SECRET` | none | sign-in with Google; the secret is required with the id |
| `VW_GITHUB_CLIENT_ID`, `VW_GITHUB_CLIENT_SECRET` | none | sign-in with GitHub; the secret is required with the id |
| `VW_SIGNUP_LINK_SECONDS` | `3600` | how long a verification or sign-in link works |
| `VW_SIGNUPS_PER_IP_PER_DAY` | `5` | signups per address per UTC day |
| `VW_SIGNUP_DENYLIST_FILE` | the packaged list | disposable email domains refused at signup |
| `VW_TRIAL_CREDIT_USD` | `10` | trial credit granted once per verified address |
| `VW_TRIAL_CREDIT_DAILY_GRANT_USD` | `500` | trial credit granted per UTC day, all accounts together |
| `VW_TRIAL_CREDIT_DAILY_SPEND_USD` | `100` | trial credit spent per UTC day, all accounts together |
| `VW_TRIAL_CREDIT_TOTAL_SPEND_USD` | none (no cap) | trial credit spent over the deployment's life, all accounts together, running jobs included; past it trial-funded jobs get `402 trial_credit_ended` |
| `VW_KEYS_PER_ACCOUNT` | `20` | active keys per account |
| `VW_SESSION_SECONDS` | `604800` | how long a browser session lasts |
| `VW_BILLING` | `per_job` | `per_job` or `contract` |
| `VW_JOB_PRICE_USD` | `0.02` | price per completed job, any task class without its own |
| `VW_JOB_PRICES` | none | per task class: `arith=0.01,trace=0.05` |
| `VW_SHADOW_PRICE_USD` | the job price | price per completed shadow job |
| `VW_GAS_ESTIMATE_USD_PER_JOB` | `0` | gas recorded in each job's execution cost |
| `VW_LOW_BALANCE_BPS` | `2000` | low-balance email below this share of the last grant |
| `VW_TOPUP_INSTRUCTIONS` | ask the operator | how to add credit, in `402` answers and emails |
| `VW_SHADOW_WORKERS` | `2` | shadow jobs run at once |
| `VW_SHADOW_QUEUE_MAX` | `1000` | shadow jobs accepted and unfinished |
| `VW_SHADOW_RETENTION_DAYS` | `30` | how long shadow job content is kept |
| `VW_BENCHMARK_FREE_RUNS_PER_ACCOUNT` | `3` | free benchmark runs per account |
| `VW_BENCHMARK_FREE_DAILY_USD` | `25` | model spend of all free benchmark runs per UTC day |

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
- Card or invoice checkout. Paid credit is added with `admin add-credit`.
- "Providers" are model names inside one process, not independent parties. Commit and reveal happen
  inside the in-memory backend; nothing is on a chain.
- Live mode. Implemented and tested against a mocked HTTP transport only. It has never made a real call.

## Not done

- No checkout, no refunds of paid credit, no invoices.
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

## Market mode (`VW_MODE=market`)

In market mode the service is a relayer for an open provider market that settles through the
`WorkSettlement` contract (`../contracts`). It holds no model keys and calls no model: registered
providers answer, and the contract pays a provider only when its answer equals the final answer.
By default nothing in this package sends a transaction or makes a payment for settlement: with the chain
backend it builds and simulates transactions and hands them, unsigned, to an operator. With
`VW_MARKET_SEND=1` the service signs those same stored transactions with the relayer role's key and submits
them itself, inside the limits described under "Keys by role, and sending". The contract owner's key is never
configured in the service, in either case.

```
caller ── POST /v1/answers ──> relayer ── signed quotes, commit, reveal ──> providers (HTTP, vw-provider/2)
                                  │                                           │ wrapped providers buy each
                                  │ pullAndSettleBatch (unsigned, simulated)  │ answer upstream over MPP
                                  ▼                                           ▼
                             operator sends ──> WorkSettlement on Tempo   MPP directory services
                             (or the service, with VW_MARKET_SEND=1)
```

### Three ways to pay

1. **API key (custodial convenience).** `POST /v1/answers` with `Authorization: Bearer <key>`. The service
   signs the job authorization from a caller account whose key the service holds
   (`VW_MARKET_CUSTODIAL_KEY`), and debits the key's credit for what the contract charges. **This path is
   custodial**: the credit behind an API key is a number in this service's database, the on-chain credit
   belongs to the service's own account, and you are trusting the operator for both. It exists so that a
   caller without a wallet can try the service.
2. **Caller-signed (non-custodial).** The caller opens a Tempo channel whose payee is the contract, locks its
   credit, asks `POST /v1/jobs` for the job authorization, checks and signs it, and sends it to
   `POST /v1/answers` (optionally with a channel voucher, or to `POST /v1/vouchers`). The contract charges the
   caller's own credit; the service never holds a key that can spend it. `vw_client.caller` builds the typed
   data, checks what the relayer proposed (`CallerAccount.check`), and verifies the `JobSettled` event
   against the authorization and the answer (`verify_settlement`). It opens nothing on-chain itself.

3. **MPP (a stock MPP client, no account, no walkthrough).** `POST /v1/answers` with no API key and no signed
   authorization answers `402` with a standard MPP challenge: method `tempo`, intent `charge`, an amount that
   is an escrow of the most the job can cost, and the currency and recipient from configuration. The buyer is
   finally charged what the job cost at market price and the rest is refunded. The client pays and repeats the request with
   `Authorization: Payment <credential>`; the service verifies the credential with pympp, including a read of
   the transfer on-chain, runs the job and returns the answer with a `Payment-Receipt` header and the
   service's own `receipt_id`. **This path is custodial for the duration of one job**: the payment goes to the
   service's recipient address, and the job is authorised and funded from the service's caller account
   exactly as on the API-key path. See "Paying with a stock MPP client" below.

With `VW_MPP_RECIPIENT` unset there is no MPP path, and a request with no key and no authorization gets the
older `402` (intent `session`, recipient = the contract) that only describes the channel to open and points
to `/v1/jobs`; a stock client cannot complete that one.

### Paying with a stock MPP client

Set `VW_MPP_RECIPIENT` (the address that receives payments) and `MPP_SECRET_KEY` (at least 32 characters; it
binds the challenges this service issues). `VW_MPP_CURRENCY`, `VW_MPP_CHAIN_ID` and `VW_MPP_RPC_URL` say which
token on which chain, and which node the service reads the transfer from; in market mode the currency and
the node default to the market's. Two endpoints take the payment: `POST /v1/answers` and `POST /v1/benchmarks`.

- **Price of an answer: the winning provider bids and the fees, nothing below cost.** A Tempo `charge` is one amount paid
  before the job runs, so the `402` names an **escrow**: the most a job in the task class can cost at the
  providers' current bids (the two dearest low-cost bids, the mid rung and the last rung, each with the caller's
  half of the contract's percentage fee, plus the flat fee), plus the settlement gas the flat fee does not
  cover (`VW_GAS_ESTIMATE_USD_PER_JOB` less the flat fee, never below zero; the flat fee exists to pay that gas,
  so it is not charged twice). The job's budget at the contract is that escrow less the gas share, so a job can
  never cost more than was paid. Once the job is delivered the payment **keeps what the job actually cost**:
  the contract's charge (the bids of the providers it paid, their fee and the flat fee) and the gas share. An
  agreed job pays the two low-cost providers only; an escalated one pays the rung that decided. The rest of the
  escrow is a **refund** (below). The escrow moves with the providers' bids; `GET /v1/info` (`mpp.answer_price`,
  `mpp.pricing`), `/openapi.json` and the `402` (`offer.pricing`) say all of this. The answer's `payment` and
  `GET /v1/payments/{payment_id}` show `cost` (`charged_by_contract`, each provider paid and its role, `fee`,
  `flat_fee`, `settlement_gas`, `refund_gas`), `kept`, and `refund` (status, amount, the transfer's hash).
  There is no `VW_MPP_MARGIN_BPS` any more; a deployment that still sets it refuses to start.
- **Price of a benchmark.** `VW_BENCHMARK_PRICE_USD` (default 49), fixed.
- **Only the `push` mode is offered.** The client broadcasts its own transfer and sends the transaction hash
  as the credential. The service never co-signs or submits a payer's transaction; verifying a payment costs
  it three reads (`eth_chainId`, `eth_getTransactionReceipt`, `eth_getTransactionByHash`).
- **Replay.** A transfer buys one thing once. The transaction hash is claimed in the database
  (`mpp_payments`, primary key) before any work starts; a second request with the same credential gets
  `409 credential_already_used`, also when both arrive at the same moment (tested with six at once: one
  answer). A buyer whose connection broke after paying therefore cannot fetch the answer by repeating the
  request: `GET /v1/payments/{payment_id}` shows what the payment bought, but the `payment_id` is in the lost
  response, so in that case the operator looks the payment up by transaction hash
  (`admin list-mpp-payments`).
- **A price that changes between the challenge and the payment.** The challenge is valid for
  `VW_MPP_CHALLENGE_SECONDS` (default 300). A credential for a challenge this service issued is honoured at
  the amount that challenge named until it expires, whatever the price is by then. An expired or forged
  challenge, or one for another request body, gets a fresh `402` at the current price.
- **Refunds.** Every payment whose purchase cost less than it paid has a refund on its record
  (`payment.refund`): the whole amount when nothing was delivered (no answer, a job that could not run or whose
  bids rose above the escrow, a benchmark that failed or was cut off; `payment.status` is then `refund_owed`,
  with a `notice` in plain words, and a failed job answers `502 job_failed_after_payment`), and the unused part
  of the escrow when an answer was delivered (`status` stays `delivered`). `refund.status` is `owed`, then
  `sending` and `sent` (with `reference`, the refund transfer's hash), or `kept` with a `note`.
  - **With `VW_MPP_AUTO_REFUND=1`** the service sends it (`mpp_refunds.py`), on the answer jobs' 30-second
    timer right after the reconcile below, usually within a minute. It is one `transfer(payer, amount)` of the
    same token, signed by the custodial caller key (`VW_MARKET_CUSTODIAL_KMS_KEY`), which must therefore be the
    address of `VW_MPP_RECIPIENT` (the service refuses to start otherwise), so a refund only moves money that
    payments brought to that address. The transfer's own network fee is taken from the refund: the refund is
    reduced by the most that transaction can cost (its gas limit times its max fee per gas), so the service
    never pays for it. A refund that would be smaller than that fee, or than `VW_MPP_MIN_REFUND` (default 100
    base units, $0.0001), is not worth a transaction and is `kept`; the record says so and why.
  - **Never twice, never more than paid.** Only a refund in `owed` can be signed, and the ledger records it
    with `net + gas <= owed <= amount paid` in the same statement that moves it to `sending`, together with the
    signed transaction, its nonce and hash, before it is broadcast. After a restart a refund in `sending` is
    looked up by hash and, while its nonce is unused, broadcast again byte for byte, so it can be mined once
    at most. It is signed again only when the chain shows the first one can never be mined: it reverted (no
    token moved), or its nonce went to another transaction and, ten minutes after it was sent, the node knows
    neither the transaction nor a receipt. A successful receipt is final. After three failures it is left for
    the operator. One refund is in flight at a time, serialised across processes by a lease row.
  - **Caps:** `VW_MARKET_MAX_FEE_PER_GAS` (required), `VW_MARKET_MAX_GAS`, and `VW_MPP_REFUND_DAILY_USD`
    (default 50) of refunds per UTC day; beyond any of them refunds wait and the log says `ALERT refunds:`.
    Mainnet needs `VW_MARKET_ALLOW_MAINNET=1`; the node's chain id is checked before every pass and broadcast.
  - **Without it** the refund stays `owed`: the operator lists it (`admin list-mpp-payments --refunds`), sends
    it by hand to the payer's address and records it with `admin mark-refund-paid --payment-id pay_.. --tx
    0x..` (which sends nothing). In that case the operator pays the transfer's fee.
- **Paid, and the process running the job stopped** (a restart, a crash, a deployment that did not wait).
  The answer job carries its `payment_id`. Every 30 seconds, right after the sweep that marks failed the
  jobs whose heartbeat is more than two minutes old, the service reconciles the payments: one whose job was
  marked failed, or is still `running` with a heartbeat that old, becomes a refund of the whole amount, so within about
  three minutes of the process stopping rather than at the next start. A job in a live process renews its
  heartbeat, so its payment is never touched. A payment with no such job (a benchmark between payment and
  acceptance, or a job stored before this link existed) becomes a refund owed only once it has been
  `running` for 15 minutes, as at start. A delivery that comes after the refund was recorded changes
  nothing.
- **What the payer gets to keep.** For an answer: the answer, the `receipt_id` and the `payment_id`. None of
  them is a credential: no keyed route accepts a receipt id, a payment id or a payment credential in place of
  an API key. For a benchmark: an `access_token` (`vwb_..`), shown once, stored hashed on that benchmark's
  row, accepted only by `GET` and `DELETE /v1/benchmarks/{id}` of that one benchmark and by nothing else.
- **A node that cannot be read** gives `503 payment_unverifiable` with `Retry-After`; the credential is not
  consumed and can be sent again.

Discovery: `GET /openapi.json` is OpenAPI 3.1 with `x-service-info` and, on both paid operations,
`x-payment-info` (intent, method, currency, amount in base units or `dynamic`) and a `402` response. The test
suite checks it with pympp's own validator (`mpp.discovery.validate`). It also has the fields MPPscan lists an
endpoint by (`info.x-guidance`, a contact, `price` in USD and `protocols`, an auth mode on every operation).
An empty `POST /v1/answers` (no body, or `{}`) is answered with the 402 and not a 422, because directories probe
that way. If a client pays that challenge, nothing is run and the payment is refunded, after all other refunds
and within a tenth of the daily refund cap. Any other invalid
request is still refused before a price is asked.

Tested with pympp's stock client against the running app and a scripted Tempo node
(`tests/test_mpp_payments.py`, and the pricing and refunds in `tests/test_mpp_refunds.py`, where the refund is a
signed Tempo transaction the scripted node decodes and applies); never with a real payment or a real refund. See "Not verified without a real payment" in
`../deploy/README.md`.

### Keys by role, and sending

Every signature the service makes goes through one interface, `vw_client.signers.Signer` (address,
`sign_digest`, `sign_transaction`), with two implementations: a local key (tests, local trials, testnet
keystores) and a key in AWS KMS (key spec `ECC_SECG_P256K1`; the process may only call `kms:Sign` on a digest
and `kms:GetPublicKey`; credentials come from the AWS default chain, on ECS the task role, and are never read
from configuration). Each role has its own key, and the service refuses to start when two roles resolve to
the same address:

| Role | Signs | Local key | KMS key |
|---|---|---|---|
| custodial caller | job authorizations (and vouchers) of the API-key, trial and MPP paths | `VW_MARKET_CUSTODIAL_KEY` | `VW_MARKET_CUSTODIAL_KMS_KEY` |
| relayer | settlement, `pull` and post transactions, only with `VW_MARKET_SEND=1` | `VW_MARKET_RELAYER_KEY` | `VW_MARKET_RELAYER_KMS_KEY` |
| provider (a separate process, `vw_client.provider_cli`) | commits, reveals, answers, quotes, registration | `"key_env"` in its config | `"kms_key"` in its config |
| upstream MPP payer of a wrapped provider | the provider's own payments to directory services | `"payer_key_env"` | not possible: pympp 0.32 signs with the raw key (`TempoAccount.private_key`), it has no signer hook |
| contract owner | upgrade, fee, caps, allowlists | **never configured** | **never configured** |

The owner's actions stay out of the service entirely. There is no setting, code path or deployment secret
for the owner key; it belongs with whoever administers the contract.

`VW_MARKET_SEND=1` turns on the sender (`sender.py`). It takes the batches the relayer stores and:

- checks the node's chain id against `VW_MARKET_CHAIN_ID` at the start of every pass and again immediately
  before every broadcast. Chains come from `VW_MARKET_ALLOWED_CHAINS` (default `31337,42431`); mainnet (4217)
  additionally needs `VW_MARKET_ALLOW_MAINNET=1`;
- sends only a stored batch, only to `VW_MARKET_SETTLEMENT_ADDRESS`, with no value;
- dry-runs it first (`eth_call`, `eth_estimateGas`) from the relayer's address, and sends nothing when that
  reverts;
- reads the nonce from the node (`pending`) for every send, keeps one transaction in flight at a time, and
  serialises sends with a lease row in the database on top of a process lock, so a restart or a second
  process cannot reuse a nonce;
- refuses a transaction whose fee is above `VW_MARKET_MAX_FEE_PER_GAS` or whose gas is above
  `VW_MARKET_MAX_GAS` (default and maximum 30,000,000, Tempo's cap), and stops sending until the next UTC day
  once the day's gas spend, counted with the worst case of what is in flight, would pass
  `VW_MARKET_DAILY_GAS_USD`. Each of these is logged at CRITICAL with the prefix `ALERT sender:` and shown in
  `GET /v1/info` (`paths.sending`) and `admin send-status`;
- pays gas in a stablecoin (`VW_MARKET_FEE_TOKEN`, default the settlement token; a Tempo transaction), or with
  `VW_MARKET_FEE_TOKEN=none` sends a plain EIP-1559 transaction (a local node);
- records each transaction before broadcasting it, waits for the receipt and passes it to the same `confirm`
  path the operator's `admin confirm-batch` uses, so jobs are marked settled only on what the chain shows;
- replaces a transaction that has no receipt after `VW_MARKET_STUCK_SECONDS` (default 60): same nonce and
  call, fee a quarter higher, still under the cap;
- leaves a batch for the operator after `VW_MARKET_SEND_ATTEMPTS` (default 3) failed dry runs, refusals or
  reverts (`admin retry-batch --id N` clears the count).

`VW_MARKET_SEND`, `VW_MARKET_CHAIN_ID`, `VW_MARKET_MAX_FEE_PER_GAS` and `VW_MARKET_DAILY_GAS_USD` have no
defaults: the service refuses to start with sending on and any of them missing. The sender has been run only
against a scripted node (`tests/test_sender.py`); see `../deploy/README.md` for what that leaves unverified.

### What the caller is charged

- **No answer: nothing.** When the pair disagrees and neither a mid nor a trusted answer decides the job, the contract
  settles it as unresolved with a charge of zero. The custodial path holds `max_price` on the key while the
  job runs and releases all of it.
- **Agreement:** the two low-cost prices plus the fee. **Resolved:** the deciding provider's price (the mid
  provider's or the trusted provider's), plus every other provider of the job whose answer equals the final
  answer, plus the fee. The answer body and the receipt say which rung decided (`decided_by`: `low_cost`,
  `mid`, `trusted` or `nobody`). A provider whose answer does not
  match is not paid, whatever it spent upstream.
- **Never more than the budget** in the signed authorization (`max_price` on the custodial path).
- **Refunds and partial captures.** There are none after settlement: a settled job is final. Before
  settlement nothing has been captured, so there is nothing to refund on-chain. On the custodial path the
  key is debited when the answer is returned; if the settlement is later rejected by the contract or
  expires unsent, the key is credited back in full (`refund:<receipt>` in the ledger). Marking the job
  rejected and writing that credit are one database transaction (`MarketStore.reject`), so a job is never
  rejected without its refund nor refunded twice. Upstream, a wrapped
  provider that pays for a model call and gets no usable answer bears that cost itself; it is priced into
  its bid through the pass rate.

### The three-rung ladder: one job per request

The ladder is in the contract (domain version 3). One request is one `JobAuthorization`, one job and one
settlement. The authorization names the low-cost pair, a **mid provider** (`midProvider`, `maxPriceMid`; both
zero for a job without a middle rung) and the trusted provider, and its budget covers all four with the
percentage fee, plus the contract's flat per-job fee once.

**Flat fee.** The contract's owner can set a flat fee per job (`flatFee()`, at most 10,000 units), charged to
the caller once and credited to the treasury on every outcome that pays somebody, never on a job without an
answer. The relayer reads it, writes `maxFlatFee` into the authorization (exactly the contract's fee, or
`MarketSettings.max_flat_fee` if the operator allows for a rise), counts it in the budget and in the price
`worst_case` quotes, refuses a signed authorization whose `maxFlatFee` is below the contract's fee
(`flat_fee_above_max`), and reports it as `flat_fee` in the answer, the receipt, `/v1/jobs` and `/v1/info`.
`fee` is everything the treasury got, the flat fee included.

**Deposit caps.** The owner can cap the credit of one account and the total of a token (`setCaps`). A voucher
that would exceed a cap is refused whole by the contract. `/v1/info` and the 402 publish the caps
(`deposit_caps`), `/v1/jobs` returns the caller's `credit` with the `room` left for it, and a voucher that
does not fit gets `409 deposit_cap_exceeded` with that room, so the caller signs a smaller one.

**A provider without an answer is replaced before anybody signs.** Before the authorization is written the
relayer asks the chosen pair whether it has an answer (`POST /v1/prepare`): each provider runs its model on
the prompt and says yes or no, nothing else; the answer stays private until commit and reveal. A provider
that says no is replaced (one that said yes is kept), and only when no other pair exists is it named all the
same and asked for a commitment it will never open (`blank_ok`), so that the job still reaches the mid and
trusted rungs. On the custodial path this is invisible (an API key, or the operator's own trial budget,
stands behind the request). On the caller-signed path it means one job signature in the common case, and it
is done only when all of these hold:

- `POST /v1/jobs` carries `request: {issued_at, signature}`: the caller key's signature over the EIP-712
  message `JobRequest(address caller,bytes32 promptHash,bytes32 taskClass,uint256 issuedAt)` in the
  `VerifiedWorkMarket` domain (version 1, the chain id, the settlement contract's address). `promptHash` is
  keccak256 of the prompt's UTF-8 bytes and `taskClass` the task class id. `issued_at` must be within 300
  seconds of the relayer's clock, and each signed request is accepted once (`stale_request`,
  `bad_request_signature`, `request_replayed` otherwise). `CallerAccount.sign_request(prompt, task_class,
  issued_at)` in `vw_client.caller` produces the object and `request_typed_data` the document for a wallet.
  The message is not a settlement message and moves no money; it only proves who is asking.
- the caller's credit at the contract is locked and covers a job;
- the caller has left fewer than `prepare_unsigned_per_hour` (30) prepared proposals unsigned in the last hour.

Without the signed request, or beyond those bounds, the proposal is written without asking (`prepared:
false` in the reply), a provider with no answer declines at commit, and `/v1/answers` returns
`409 provider_declined`: nothing is charged, the nonce is unused, and the next `/v1/jobs` passes that
provider over. So a stranger who names a funded caller makes no provider work and uses none of that caller's
allowance. `POST /v1/jobs` is also limited per requester address (`VW_MARKET_JOBS_PER_IP_PER_MINUTE`, 20), on
top of the general per-address limit, and each provider keeps its own bounds
(`Limits.prepares_per_caller_per_hour`, `prepares_per_hour`; zero: prepare is not offered and the relayer
falls back to signing again). Two limits of this check: used requests are remembered in the relayer's
process, not in the database, and a caller whose account cannot produce a secp256k1 signature gets no
prepare.

1. The relayer asks A and B. If their answers agree, it settles the job as Agreed.
2. Otherwise it asks the mid provider (`POST /v1/mid`), giving it both signed commitments, which the mid
   provider signs together with its answer (`MidAnswer`). If that answer equals a revealed low-cost answer,
   the job settles as MidDecided: the mid provider and the matching low-cost provider are paid, and the
   trusted provider is never asked.
3. Otherwise it asks the trusted provider and settles with both the mid answer and the trusted answer
   carried. The trusted answer decides; the mid provider is paid only if its answer equals it.

Who decided and who is paid is the contract's rule, not the relayer's: the settlement only carries the
signatures. The mid provider must hold the `mid` role and be on the contract's **mid allowlist**
(`setMidProvider`), the trusted provider the `trusted` role and the trusted allowlist; the two lists are
separate, and the relayer picks a mid provider only if it asks less than the trusted one. With
`VW_MARKET_LADDER=0`, or when no mid provider is available, jobs name none.

**Nonces are consecutive per caller.** The contract keeps used nonces in a bitmap, one storage word per 256
nonces, and a new storage word costs about 250,000 gas on Tempo. The relayer therefore counts nonces per
caller in its database (`market_nonces`), starting for a caller it has not served at `time << 16`, so that
256 consecutive jobs share one word and a new database never walks over nonces an older one used.
`POST /v1/jobs` takes an optional `nonce`; leave it out and the relayer hands out the caller's next one.

The vendor-family rule (`VW_MARKET_CROSS_FAMILY`, default on) never pairs two low-cost providers of the same
declared family. The family is the provider's own signed claim in its registration; the operator checks it
when approving.

### Providers

A provider is an HTTP server speaking `vw-provider/2` (specified in `vw_client/provider_protocol.py`; the
reference server is `vw_client/provider_server.py`, run with `python -m vw_client.provider_cli`):

| Call | Purpose |
|---|---|
| `GET /v1/provider` | address, roles, task classes, family, chain, contract, token |
| `POST /v1/quote` | a signed price for a task class, valid for a few minutes (a standing bid) |
| `POST /v1/commit` | the job authorization and prompt in; a signed `ProviderCommit` out. The answer is bought here |
| `POST /v1/reveal` | the other provider's signed commit in; a signed `ProviderReveal` and the answer out |
| `POST /v1/trusted` | both signed commits in; a signed `TrustedAnswer` over both commitments and the answer out |
| `POST /v1/settled` | a hint that a job settled, so the provider can update its pass rate |
| `POST /v1/chat` | a conversation and a maximum price in; one turn, its token counts and its price out. Only from a provider whose `/v1/provider` carries `chat`. Not a job: nothing is signed or settled (`vw_client/chat.py`) |

Registration is `POST /v1/providers` with address, endpoint, task classes, roles and family, signed by the
provider's key (EIP-712, domain `VerifiedWorkMarket`). It is kept in this service's database; there is no
on-chain registry. A new provider waits for
`python -m vw_service.admin set-provider --address 0x.. --status approved --issued-at N`, where N is the
`issued_at` that `admin list-providers` showed for the registration the operator looked at: if the provider
registered again in between, the approval is refused and nothing changes. So does an approved
provider that registers again with another endpoint, task classes, roles or family: it returns to pending and
is offered no job until approved again (only the access token rotates without that; a suspended provider
stays suspended). A registration must be issued within ten minutes of the service's clock and later than the
stored one, so an old one cannot be replayed.

**Wrapped providers** are reference providers the operator runs around a model bought over MPP. Each has its
own signing key, is paid through the contract like any other provider, and so only earns when its answer
matches. Its standing bid per task class is `mean upstream cost / observed pass rate x (1 + margin)`, grossed
up for its half of the fee, with rolling windows for cost and pass rate and a floor at expected cost
(`vw_client/bids.py`). **Independent providers** are anyone else's servers; model access is pluggable
(MPP upstream, an OpenAI-compatible endpoint, or recorded answers).

**A provider only works for jobs the contract backs.** A model call costs the provider money, so the
reference provider refuses to start without a funds check (`allow_unfunded_jobs` exists for tests and
recorded answers). Before any model call it verifies the caller's signature on the job authorization and
reads the contract (`eth_call` only): the caller's credit covers the budget on top of its other open jobs,
the credit is locked until the job's expiry, the trusted provider is allowlisted, the fee is within
`maxFeeBps`, the nonce is unused; if the contract cannot be read, the job is refused. It accepts requests
only with the access token it put into its signed registration (the registration signs the token's hash),
so only relayers it registered with can give it work; this service stores that token and sends it only to
that provider. It also limits new jobs per caller per minute and caps what one caller's unsettled jobs
could owe it.

**Provider endpoints are untrusted input.** The relayer calls URLs that registrants chose, so every request
goes through `safe_http.py`: https only, the host name is resolved and every address must be a global
address, the connection is pinned to the checked address (original Host header and TLS server name),
redirects are never followed, and the check runs on every call, not only at registration. Registration
answers every probe failure with the same error. `VW_MARKET_ALLOW_LOOPBACK_HTTP=1` allows a literal
`127.0.0.1` or `localhost` for local development and tests only. The operator's own providers in the same
task (a sidecar on plain http) are listed exactly in `VW_MARKET_LOCAL_PROVIDER_ENDPOINTS`: each entry is
`http://127.0.0.1:PORT`, optionally with a path, and the service refuses to start with anything that is not
a literal loopback address with an explicit port. A registration must name one entry exactly, and every call
must go to an entry's path followed by one protocol operation (`/v1/quote`); any other loopback URL, another
port or path, or `localhost`, is refused as before, and redirects are still never followed.

### Upstream payments: charge or session

Each wrapped provider's upstream is configured with an `intent`. The default is **charge**.

| | charge (default) | session |
|---|---|---|
| On-chain | one payment transaction per model call, about 46,000 gas | two transactions per session (open and close); vouchers in between are signatures, off-chain |
| Network fee per call, floor (0.6 gwei) | 0.0000276 USD (computed: 46,000 x 0.6e9 / 1e18) | none per call; open 0.000177 USD first time or 0.000034 re-opened, close 0.000048 USD, per session |
| Network fee per call, cap (12 gwei) | 0.000552 USD (computed) | none per call; open 0.00354 or 0.00067 USD, close 0.00095 USD, per session |
| Who pays that fee | the challenges of `*.mpp.tempo.xyz` services say `feePayer: true`: the service sponsors it. Locus-run services do not say so: the payer pays | the payer pays for open and close unless sponsored |
| Latency | every call waits for its payment transaction to be accepted before the model runs | no chain wait per call |
| Visibility | every model call is a transaction on Tempo that anyone can count | two transactions however many calls |
| Money at rest | none | a deposit up to the session deposit cap is locked until close |
| Amount paid | the amount in the challenge, in full. Those quotes are the worst case for `max_tokens` (see the table below), so a short answer still pays for the full limit | not measured; a session can in principle be charged what was used |

The session gas figures are the channel figures measured in `../contracts/README.md`; the 46,000 is the
owner's figure for one charge and was not measured here. For the 180-task set (about 517 model calls) the
network fee of charge is about 0.014 USD at the floor and 0.29 USD at the cap in total. The larger cost of
charge is the last row, not the gas: keep `max_tokens` as low as the task allows.

### Pricing (read on 2026-12-15, nothing was paid)

Labels: **challenge** = read from the `WWW-Authenticate` header of an unpaid request's 402 answer;
**directory** = read from the public listing at mpp.dev (model services post no per-model price there:
"dynamic"); **list** = OpenRouter's posted price per million tokens; **computed** = arithmetic on those.
Prompt of about 60 tokens. Regenerate with `python -m vw_client.mpp_directory table`.

| Model | Service | Intent | max_tokens | Quote, USD (challenge) | Worst case at list price, USD (computed) | Quote / list (computed) |
|---|---|---|---:|---:|---:|---:|
| openai/gpt-oss-120b | openrouter | charge | 1024 | 0.000450 | 0.000374 | 1.20 |
| openai/gpt-oss-120b | openrouter | charge | 3000 | 0.001085 | 0.001085 | 1.00 |
| deepseek/deepseek-v4-flash | openrouter | charge | 1024 | 0.000270 | 0.000190 | 1.42 |
| deepseek/deepseek-v4-flash | openrouter | charge | 3000 | 0.000545 | 0.000545 | 1.00 |
| google/gemma-3-27b-it | openrouter | charge | 1024 | 0.000240 | 0.000169 | 1.42 |
| google/gemma-3-27b-it | openrouter | charge | 3000 | 0.000485 | 0.000485 | 1.00 |
| mistralai/mistral-small-3.2-24b-instruct | openrouter | charge | 1024 | 0.000275 | 0.000209 | 1.31 |
| mistralai/mistral-small-3.2-24b-instruct | openrouter | charge | 3000 | 0.000605 | 0.000605 | 1.00 |
| openai/gpt-6-luna | openrouter | charge | 1024 | 0.000600 | 0.000518 | 1.16 |
| openai/gpt-6-luna | openrouter | charge | 3000 | 0.001506 | 0.001506 | 1.00 |
| anthropic/claude-haiku-5.5 | openrouter | charge | 1024 | 0.000600 | 0.000518 | 1.16 |
| anthropic/claude-haiku-5.5 | openrouter | charge | 3000 | 0.001506 | 0.001506 | 1.00 |
| anthropic/claude-sonnet-5.5 | openrouter | charge | 1024 | 0.012000 | 0.010360 | 1.16 |
| anthropic/claude-sonnet-5.5 | openrouter | charge | 3000 | 0.030124 | 0.030120 | 1.00 |
| claude-haiku-5-5 | anthropic-chat | session | 3000 | 0.001732 | n/a | n/a |
| claude-sonnet-5-5 | anthropic-chat | session | 3000 | 0.034636 | n/a | n/a |
| claude-haiku-5-5 | anthropic-messages | session | 3000 | 0.001732 | n/a | n/a |
| claude-sonnet-5-5 | anthropic-messages | session | 3000 | 0.034636 | n/a | n/a |
| openai/gpt-6-luna | openai | session | 3000 | 0.001506 | 0.001506 | 1.00 |
| openai/gpt-oss-120b | openai | session | 3000 | 0.001085 | 0.001085 | 1.00 |
| deepseek-chat | deepseek | charge | 3000 | 0.014946 | n/a | n/a |
| deepseek-chat | deepseek | charge | 256 | 0.004080 | n/a | n/a |
| mistral-small-latest | mistral | charge | 3000 | 0.010423 | n/a | n/a |
| mistral-small-latest | mistral | charge | 256 | 0.008000 | n/a | n/a |
| openai/gpt-oss-120b | groq | charge | 3000 | 0.010423 | 0.001085 | 9.60 |
| openai/gpt-oss-120b | groq | charge | 256 | 0.008000 | 0.000098 | 82.00 |

Read from it: OpenRouter over MPP quotes exactly the worst case at list price (no markup) at 3,000 tokens,
and applies a minimum at small limits. The `anthropic` service quotes 15% above OpenRouter for the same
models and offers session only. The Locus-run services (`deepseek`, `mistral`, `groq`) quote 10 to 80 times
the list worst case and take USDC.e only. Offline cost per job on the recorded task set, for comparison
(computed from recorded token usage at list prices): 0.0012 USD (ladder), 0.0018 USD (ladder, cross-family),
0.0024 USD (best two-rung), 0.0054 USD (trusted model alone). Whether a charge can cost less than its quote
is unknown until one is paid.

### Measured through this code (recorded answers, n = 180, nothing paid)

Selection and ladder through `run_job` (`python -m vw_client.selection_eval --seeds 20`):

| | Cold start: USD per job | correct | Half and half, held out: USD per job | correct | Offline analysis |
|---|---:|---:|---:|---:|---|
| two rungs | 0.00314 | 98.2% | 0.00269 | 98.3% | 0.0024 (best pair, hindsight: 0.00236 here) |
| two rungs, cross-family | 0.00401 | 98.2% | 0.00379 | 98.2% | |
| three rungs | 0.00161 | 98.9% | 0.00136 | 98.9% | 0.0012 at 98.9% |
| three rungs, cross-family | 0.00224 | 99.2% | 0.00208 | 99.4% | 0.0018 at 99.4% |
| trusted model alone | 0.0054 | 97.2% | | | 0.0054 |

Accuracy agrees with the offline analysis. Cost through the real code is 13 to 16% higher for the ladder,
because selection has to learn which pair to use instead of knowing it.

The whole market (`tests/test_market_integration.py`: a relayer and five provider servers on localhost,
three low-cost models of three families, haiku as the middle rung, sonnet as the trusted provider, every
task through signed quotes, commit, reveal and settlement into the in-memory mirror of the contract):
180 of 180 jobs settled, 58 agreed, 87 decided by the middle provider, 35 by the trusted provider, 99.4%
correct. Model cost 0.00230 USD per job; the caller was charged 0.00311 USD per job (provider margins and
the 2% fee); fees to the treasury 0.0108 USD. The books balance to the unit and no bid was ever below
expected cost. Provider profit over the run: gpt-oss-120b +0.0098 USD, deepseek-v4-flash -0.0004,
gemma-3-27b-it -0.0049 (its pass rate on one class is 12%; its bid there rose from the prior as that was
observed, and it lost money while it did), haiku +0.0218, sonnet +0.1084.

### Proofs, statistics and origin

Every job is recorded with the references that prove it, and `GET /v1/receipts/{id}` returns them under
`proofs`: the job keys, the channel id when a voucher came with the request, the settlement batch and, once
an operator has recorded it, the settlement transaction hash, and for each provider call the upstream
payment (service, intent, amount, and the reference from the payment receipt: the transaction hash for a
charge). Upstream references are what the provider reported in its reply; they are not signed, and are
shown only for wrapped providers.

`GET /v1/stats` is public, unauthenticated and cacheable (`Cache-Control: public, max-age=60`), and the same
numbers are under `stats` in `/v1/info`: jobs settled, share agreed, upstream MPP payments and their value
by directory service, distinct providers paid (wrapped and independent apart), distinct callers, settlement
transactions and total value settled, for 24 hours, 7 days and all time. They are computed only from
recorded jobs. Every job has an `origin`: `third_party`, `trial` (free runs through `/v1/try`) or `operator`
(API keys in `VW_MARKET_OPERATOR_KEY_IDS`, callers in `VW_MARKET_OPERATOR_CALLERS`, and every measurement
run). Each window reports the three apart; operator and trial traffic is never added to the third-party
numbers. With the chain backend a job counts as settled only after its batch's transaction hash was
recorded and its `JobSettled` event was read back from the chain. With the in-memory backend
`real_settlement` is false. There is no feature that generates traffic.

### Configuration (market mode)

| Variable | Meaning |
|---|---|
| `VW_MODE=market` | turns market mode on |
| `VW_MARKET_SETTLEMENT_ADDRESS` | the `WorkSettlement` proxy. Tempo testnet: `0x109dfe04AADf891C3F3445C5395B5577c0b58aAd` |
| `VW_MARKET_BACKEND` | `chain` (default) or `memory` (local trials; settles nothing real) |
| `VW_MARKET_RPC_URL` | JSON-RPC URL, chain backend. The node must be on one of `VW_MARKET_ALLOWED_CHAINS` (default 31337 and 42431); mainnet (4217) is accepted only with `VW_MARKET_ALLOW_MAINNET=1` |
| `VW_MARKET_CHAIN_ID` | the chain the node must be on. Optional while sending is off; required with `VW_MARKET_SEND=1` |
| `VW_MARKET_CUSTODIAL_KMS_KEY`, `VW_MARKET_RELAYER_KMS_KEY`, `VW_MARKET_RELAYER_KEY_ENV` | role keys: see "Keys by role, and sending" |
| `VW_MARKET_SEND` and the sender's limits | see "Keys by role, and sending" |
| `VW_MPP_*` | see "Paying with a stock MPP client" |
| `VW_MPP_AUTO_REFUND` | `1`: the service sends MPP refunds itself, signed by the custodial key, which must own `VW_MPP_RECIPIENT` |
| `VW_MARKET_RENEW_LOCK` | `1`: the service renews the custodial caller's credit lock at the contract when it has less than 15 days left, and raises the alarm below 7. Needs `VW_MPP_AUTO_REFUND=1` (same key) |
| (no setting) | With a custodial caller and `VW_BILLING=per_job`, the service compares hourly the paid credit accounts hold with the custodial caller's credit at the contract less its open jobs, logs both (`backing`), and raises the alarm once a day while the paid credit is the larger (`backing.py`) |
| `VW_MPP_MIN_REFUND` | `100` base units: a smaller refund is kept as dust |
| `VW_MPP_REFUND_DAILY_USD` | `50`: refunds sent per UTC day at most |
| `VW_MARKET_TOKEN` | settlement token, default OUSD `0x20c0000000000000000000006a37da5c996874be` |
| `VW_MARKET_CUSTODIAL_KEY_ENV` | the NAME of the variable holding the custodial caller key (default `VW_MARKET_CUSTODIAL_KEY`). Unset key: no custodial path and no trials |
| `VW_MARKET_AUTO_APPROVE` | approve registrations without an operator (default off) |
| `VW_MARKET_CROSS_FAMILY`, `VW_MARKET_LADDER` | default on |
| `VW_MARKET_OPERATOR_KEY_IDS`, `VW_MARKET_OPERATOR_CALLERS` | the operator's own API keys and caller addresses |
| `VW_MARKET_FLUSH_INLINE` | simulate a settlement batch after every job (default on) or only on `admin flush` |
| `VW_MARKET_TOKEN_KEY_ENV` | the NAME of the variable holding the key that encrypts provider access tokens at rest (default `VW_MARKET_TOKEN_KEY`). The key is 64 hex digits (`openssl rand -hex 32`) or base64 of 32 bytes. With the chain backend the service refuses to start without it |
| `VW_MARKET_WATCH_SECONDS` | how often the service flushes the queue and checks deadlines on its own (default 30; 0: only on requests and `admin flush`) |
| `VW_MARKET_JOBS_PER_IP_PER_MINUTE` | proposals (`POST /v1/jobs`) per requester address per minute (default 20) |
| `VW_MARKET_POST_MARGIN` | seconds before the end of a trusted window at which a still unsettled trusted answer is put on record (default 300) |
| `VW_MARKET_ALLOW_LOOPBACK_HTTP` | local development only |
| `VW_MARKET_LOCAL_PROVIDER_ENDPOINTS` | comma-separated exact `http://127.0.0.1:PORT[/path]` URLs of the operator's own providers in the same task; only these may be plain-http loopback. Default none |
| `MPP_SECRET_KEY` | binds the ids of the 402 challenges this service issues; at least 32 characters when `VW_MPP_RECIPIENT` is set |

Every variable, with what is required for a mainnet launch: `../deploy/README.md`.

Operator loop with the chain backend and sending off: `admin list-batches` shows unsigned transactions (a
`pullAndSettleBatch` per settlement batch, a `pull` per voucher); `admin show-batch --id N` prints one; the
operator signs and sends it with their own tooling; `admin confirm-batch --id N --tx 0x..` reads the chain
back and records the batch as sent only if the chain shows what it was for: the jobs' `JobSettled` events
(each job found is marked settled), the `Pulled` event of a voucher in that transaction's receipt, or the
posted mid or trusted answer. A batch the chain does not show stays among the unsent ones, and a voucher keeps
riding in the next settlement batch.

**Mid and trusted answers have a deadline.** From `revealDeadline + trustedWindow` on, the contract accepts
a mid or a trusted answer only if it was put on record (`postMidAnswer`, `postTrustedAnswer`) before then,
and rejects it otherwise (`MidAnswerLate`, `TrustedAnswerLate`). The relayer therefore submits jobs that carry
such an answer first, the one whose window ends soonest at the head of the batch, and five minutes before a
window ends it builds the post for every answer of every such job that is still not settled: with the memory
backend it is recorded, with the chain backend the unsigned transaction is stored as a batch (`"purpose":
"post_mid_answer"` or `"post_trusted_answer"`) and logged at level CRITICAL, because the operator must send
it before the window ends; until the contract shows the answers on record the log line is repeated on every
pass (`STILL NOT ON RECORD`). Once posted, an answer settles until the job expires and the job can no longer
be settled without it. A job whose window passed with neither is rejected by the contract; a custodial key
gets that job's charge back. A job in which the mid answer matched neither and the trusted provider gave no
answer is unresolved: the contract takes that only after the window, and then only with the mid answer on
record, so for that (rare) job the post is always needed.

**Settle before the watchers act.** A provider that revealed asks for `postReveal` halfway between its reveal
and the reveal deadline (or five minutes before the deadline, if that is later), and a post costs it about
305,000 gas. With the memory backend the relayer settles right after each request. With the chain backend
the operator must send each batch within that time, which the reveal window sets; the testnet runner sends
a batch when it is full or its oldest job has waited a quarter of the reveal window.

**Provider access tokens are encrypted at rest.** A provider's bearer token must be sent back to it on every
request, so a hash is not enough. It is stored under AES-256-GCM with the key from configuration and the
provider's address as associated data (`token_vault.py`); a copy of the database alone yields no token, and a
ciphertext moved to another provider's row does not open. Tokens stored before a key was configured are
encrypted at the next start. The key is not rotated by this code: to rotate, have providers register again.
`admin list-providers` needs no key.

### Running on Tempo testnet

One command runs the whole market against the deployed contract (`../contracts/deployments/42431.json`): a
relayer and five reference providers on localhost answering from the recorded model calls, the on-chain
preparation, N recorded tasks through the signed protocol, one job per task with the contract's ladder, settlement batches,
withdrawals, the channel close, and a report.

```bash
# Simulation: every transaction is executed by the node in eth_simulateV1. Nothing is signed for the chain, nothing is sent.
uv run python -m vw_service.testnet_run --password-file ~/vw-testnet-password \
    --owner OWNER --caller CALLER --low-cost LOW1 LOW2 LOW3 --middle MIDDLE --trusted TRUSTED --tasks 20

# The same with real transactions on Tempo testnet.
uv run python -m vw_service.testnet_run --password-file ~/vw-testnet-password \
    --owner OWNER --caller CALLER --low-cost LOW1 LOW2 LOW3 --middle MIDDLE --trusted TRUSTED --tasks 20 \
    --send --out testnet-run.json

# A simulation for somebody who holds no key: made-up keys, the owner and a token holder impersonated in the simulation.
uv run python -m vw_service.testnet_run --ephemeral-keys --tasks 20
```

The names are Foundry keystore account names (`cast wallet list`, files in `~/.foundry/keystores`); all seven
share the password in the file. Keys are decrypted in memory with eth-account and never printed, logged or
written. `OWNER` must be the contract owner if the middle provider is not on the mid allowlist or the trusted provider not on the trusted one yet, and
it is also the account that submits the relayer's transactions. What the accounts need for `--send`: the
caller the deposit in OUSD (printed at the start: the budget of one job per task plus one to spare, plus
0.05; the 0.05 comes back at the close and the rest, less what the jobs
charge, stays as the caller's credit) and every account a little of its fee token for gas
(`--fee-token ADDRESS` sends Tempo transactions that name the fee token; without it plain EIP-1559
transactions are sent and Tempo picks the account's default).

What it guarantees in code: the node must report chain 42431 and the deployment record must be for 42431,
checked before any key is read; signing and sending exist only in `testnet_run.py`, check the chain id again
before every transaction, and are unreachable without `--send`; the JSON-RPC function handed to the relayer's
backend and to the providers refuses every method except reads and simulations; with `--send` every
transaction is first dry-run with `eth_call` from its sender and the run stops there if it reverts.

The steps, in order: the owner calls `setMidProvider` for the middle provider and `setTrustedProvider` for
the trusted one (each skipped when already done); the caller opens an MPP channel whose payee is the
contract and locks its credit until the last job of the run can no longer be settled (a lock left by an
earlier run that already reaches that far is kept: `lock` can only extend one); the relayer pulls a first
voucher; tasks run in batches of `--batch-size`, a batch going out early when its oldest job has waited a
quarter of the reveal window, so that no provider's watcher has to act; the
first batch goes out as `pullAndSettleBatch` carrying a second voucher, the others as `settleBatch`; the
`JobSettled` events are read back and compared with what was computed off-chain, and the run stops before any
withdrawal if one differs; a job with a missing reveal waits for its reveal deadline (`--reveal-window`,
60 s by default, so a run takes about two minutes), during which the provider that did reveal raises its watcher alert and the runner submits its
`postReveal`; providers withdraw what they earned, less one unit if their credit was zero before (a credit
slot that returns to zero is a new slot, about 250,000 gas, at the next payment); the caller closes the
channel and the reserve refunds the rest of the deposit. The caller's final withdrawal of its leftover
credit is deferred: the credit is locked, by this run or by an earlier one, and the report says until when. The report lists gas per transaction and per job, the outcome counts, the job nonces and how many bitmap
words they fall in, every watcher alert (none in a normal run), and for every
party the change of its token balance and of its credit in the contract against what the events say it must
be, to the unit, including gas fees an account paid in the payment token. The exit code is 0 only if that
reconciliation is exact.

Two things stay behind after a run, by design: the caller's unspent credit, which is locked until the time
the report prints (about two hours after the start; the caller can withdraw it afterwards), and jobs that are neither
settled nor expired (a job with no trusted answer, which can only be settled as unresolved after the
trusted window).

What the simulation cannot show is printed at the end of every run under "not simulated": signing, nonces,
fee payment and the fee token, inclusion and receipts, and reading events back with `eth_getLogs`.

To run the pieces separately instead: recorded answers (`"access": {"kind": "recorded", ...}`) or an
OpenAI-compatible endpoint (`"kind": "openai"`) per provider with `python -m vw_client.provider_cli`, the
service in market mode with the chain backend, and an operator who sends the unsigned batches.

### The first mainnet measurement

`python -m vw_service.measure` runs the 180 recorded tasks through a relayer and five wrapped providers on
one machine. Upstream payments are real MPP payments on Tempo mainnet; settlement is the in-memory mirror,
because the contract is not on mainnet and the chain backend refuses mainnet. Every job is recorded as
`operator` traffic. What a person must provide:

- a Tempo mainnet wallet key, or a Tempo access key plus the wallet address, in `TEMPO_PRIVATE_KEY` (pympp
  reads it; this code only checks that it is set, and never prints it);
- **OUSD** on mainnet (`0x20c0000000000000000000006a37da5c996874be`) in that wallet: **5 USD** is enough.
  Worst case for 180 tasks at the quotes above is 2.84 USD (computed: 180 x (554 + 270 + 600 + 14,370) base
  units, every job calling all four models at `max_tokens` 1024); the expected figure is about 0.6 to 0.7 USD
  (computed from the call counts of the recorded run at those quotes). No separate gas token is needed for
  `*.mpp.tempo.xyz` services, whose challenges offer fee sponsorship;
- the recorded task set on the machine (`AGENT_ECONOMY_DIR`).

```bash
uv run python -m vw_service.measure --dry-run            # first: recorded answers, pays nothing
uv run python -m vw_service.measure --confirm-spend \
    --daily-cap-usd 3.00 --per-call-max-usd 0.02 --session-deposit-cap-usd 1.00 \
    --intent charge --max-tokens 1024 --tasks 180 --out measure-mainnet.json
```

Without `--confirm-spend` and all three caps it refuses to start. The caps hold for the five providers
together; a call that would pass a cap is not made and that job ends with no answer. This command has never
been run in paying mode: the payment path is tested against a mocked MPP service only.

### Open risks

- **Proxy operators.** `openrouter.mpp.tempo.xyz` is a proxy in front of OpenRouter, itself a router. Either
  can change prices, drop a model or go down, and a wrapped provider's cost and pass rate follow.
- **Markup and minimums.** None over list price at OpenRouter over MPP today at large token limits; a
  minimum applies at small ones; 15% at the `anthropic` service; 10 to 80 times at Locus services.
- **Charge pays the quote.** See above; unverified until a payment is made.
- **Rate limits.** Not documented for the MPP services and not probed. The measurement run makes one call at
  a time per provider.
- **Model availability and identity.** Model ids differ between services (`anthropic/claude-haiku-5.5` at
  OpenRouter, `claude-haiku-5-5` at the `anthropic` service), and a proxy can substitute a model. The recorded
  answers came from specific model versions; live answers may agree less often.
- **Reasoning tokens.** `max_tokens` 1024 may cut reasoning models short; raising it raises every charge.
- **Receipts carry no amount.** pympp's `Receipt` has a reference and a status but no amount, so the amount
  recorded per call is the amount of the challenge that was paid (exact for a charge; for a session it is
  the quoted amount, not a metered one).
- **Upstream references are provider-reported**, unsigned, and only as trustworthy as the provider.
- **Non-custodial jobs do not train selection** (their callers could steer it); only keyed third-party jobs do.
- **The watcher duty stays strict.** No job is dropped any more (one request is one job), but a provider
  still cannot know from anything on-chain that the relayer will settle, so its watcher asks for `postReveal`
  halfway to the reveal deadline (at the latest five minutes before it) and for `postMidAnswer` or
  `postTrustedAnswer` five minutes before the end of the answer window. The relayer's part is to settle
  before that; nothing it says replaces the settlement.
- **An answer posted by its provider and never given to the relayer** is read from its event. The contract
  rejects a settlement that leaves out an answer on record (`MidAnswerPosted`, `TrustedAnswerPosted`); the
  relayer then reads the `MidAnswerPosted` / `TrustedAnswerPosted` log (one `eth_getLogs` over the last
  200,000 blocks), checks that its fields hash to what `postedEvidence` holds, rebuilds the settlement with
  it and submits it at the next flush. The request was answered long before, without that answer: the
  customer's response and receipt are not changed, and on a custodial job the operator bears what the
  rebuilt settlement charges beyond the key's debit (`absorbed` on the job). If the event cannot be read
  or does not match the record, the job is rejected and refunded as before.
- **Jobs stored by the relayer before the contract's version 3** (authorizations without `maxFlatFee`) cannot be
  submitted; a queued one is rejected with reason `OLD_FORMAT` and refunded at the next flush.
- **Evidence was reworked in the contract** (keyed by commitment, never cleared by a settlement), which closes
  the earlier finding that a settlement short of credit erased posted evidence. The mirror follows the new
  rules and `client/tests/test_settlement.py` tests them.

### Assumptions about the contract

Kept in one place, `vw_client/settlement.py` (`ASSUMPTIONS`), and checked against `../contracts/vectors.json`
by `client/tests/test_settlement.py`: domain, type strings, job key, commitment, all five digests, all six
signatures and the expected outcome of the vector job. Not covered by the vectors and therefore still
assumptions: signatures are checked off-chain as secp256k1 only (contract signers through EIP-1271 and
Tempo's signature precompile are accepted by the contract but refused by this code before submission); the
in-memory backend computes channel ids and voucher digests with its own formula, while the chain backend asks
the reserve (`computeChannelId`, `getVoucherDigest`) and recovers the signer itself, since the testnet reserve
has no `verifyVoucher`; `JobSettled` logs are decoded by the layout in the contract source (packed `result`
word), which the vectors do not include.

## Licence

GPL-3.0-only; see `../LICENSE`.
