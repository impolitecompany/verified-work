# DRAFT pull request text for github.com/tempoxyz/mpp. Not submitted.

Written against the repository at commit b5ee8cd: the template `.github/PULL_REQUEST_TEMPLATE/service.md`,
the tests in `schemas/services.test.ts`, the `ServiceDef` type and the discovery page. The entry is in
`services-entry.ts` next to this file.

Title: Add Verified Work to the service directory

## Motivation

Verified Work sells answers that have been checked by agreement. A request goes to two low-cost models from
different vendors, each behind a commit and reveal so neither can copy the other. If their answers are equal
the job is done. If not, a mid-priced model answers, and only if it matches neither does a top model decide.
Model providers are an open market settled by a contract on Tempo (`WorkSettlement`), which pays a provider
only when its answer equals the final answer. The same service sells a fixed-price benchmark of this method
against single models on the buyer's own examples.

It serves agents and developers who want a cheap answer they can rely on more than one cheap model's, without
paying a top model for every request.

- **Service name:** Verified Work
- **Live service URL:** TODO
- **Provider URL:** https://github.com/impolitecompany
- **OpenAPI or API reference URL:** TODO/openapi.json

## Summary

- [ ] The service is live and accepts MPP payments. NOT YET: see "Before submitting".
- [ ] This PR adds or updates a listing in `schemas/services.ts` or its directory logo. Draft only; no logo.
- [ ] Listed endpoints, prices, and payment methods match the live service. To be checked against the live
      `/openapi.json` on the day.
- [ ] Public documentation is stable and accessible. The repository README is public; the host is not up.
- [ ] `pnpm generate:discovery` succeeds. Not run.
- [ ] `pnpm check:types` passes. Not run.
- [ ] `pnpm build` succeeds. Not run.

## Key design considerations

- **Integration:** first-party.
- **Payment methods and intents:** method `tempo`, intent `charge`, OUSD on Tempo mainnet (6 decimals). Push
  mode only: the client broadcasts its own transfer and presents the transaction hash; the service verifies
  it by reading the chain and never co-signs or submits a payer's transaction. `POST /v1/answers` is priced
  per request (dynamic, fixed before the job runs); `POST /v1/benchmarks` has a fixed price.
- **Provider relationship:** we own and operate the service and the settlement contract. The model providers
  behind it are independent parties, or providers we run that buy their answers from services in this
  directory over MPP; `GET /v1/stats` reports those upstream payments and reports the operator's own traffic
  apart from customers'.
- **Directory fit:** not a proxy for one model API and not a duplicate of a listing: the product is the check
  by agreement and the settlement that pays only matching answers. Production readiness is the open point:
  see below.

Things a reviewer should know, stated plainly:

- The MPP path is custodial for the duration of one job: the payment goes to the service, and the service's
  own caller account authorises and funds the job at the contract. A non-custodial path exists (the caller
  funds a Tempo channel whose payee is the contract and signs each job), but it is not an MPP credential flow
  and is not what this listing advertises.
- When a paid job ends with no answer, the service owes the full amount back, says so in the response and on
  `GET /v1/payments/{payment_id}`, and the operator sends the refund by hand. Refunds are not automatic.
- A payment buys one response once. A client that loses the response after paying cannot fetch it by sending
  the credential again (it gets `409 credential_already_used`).

## Directory requirements and where this service stands

From the PR template:

| Requirement | Status |
|---|---|
| Live and accepts MPP payments | Not met: not deployed. Implemented and tested with pympp's stock client against the app and a scripted Tempo node; never with a real payment |
| Entry in `schemas/services.ts` | Draft written, never applied to a checkout |
| Listed endpoints, prices and payment methods match the live service | Cannot be checked until live. The entry's dynamic price hint and the benchmark amount are marked TODO |
| Public documentation stable and accessible | Partly: README in the public repository; `llmsTxt` points at it. No docs site |
| `pnpm generate:discovery`, `pnpm check:types`, `pnpm build` | Not run |
| Motivation, integration, payment methods and intents, provider relationship, directory fit | Written above |
| Optional icon `schemas/icons/verified-work.png` (square PNG, 96 to 1024 px, up to 256 KiB) | Not made |

From `schemas/services.test.ts` and the `ServiceDef` type:

| Requirement | Status |
|---|---|
| `id` matches `^[a-z0-9-]+$` and is unique | Met (`verified-work`; uniqueness to be checked against the file on the day) |
| `name` and `serviceUrl` unique | Name met as far as read; `serviceUrl` TODO |
| `url` and `serviceUrl` are https | `url` met; `serviceUrl` TODO |
| Non-empty description | Met |
| Categories from the allowed list, no duplicates | Met (`ai`) |
| `integration` is first-party or third-party | Met |
| Tags lowercase kebab-case, unique | Met |
| At least one payment with method, currency and decimals | Met |
| `realm` and `intent` | `intent: "charge"` met; `realm` must equal the live `VW_MPP_REALM` (TODO) |
| Provider name and URL | Met |
| At least one endpoint; routes are `METHOD /path` and unique | Met |
| `amount` is a numeric string in base units | Met (`49000000`), to be confirmed against the live price |
| Not both `amount` and `dynamic`; no `amountHint` without `dynamic` | Met |
| `owners` with the numeric GitHub id | TODO |
| A `healthCheck` fixture that is safe to repeat, or `false` | Met: an unpaid `POST /v1/answers` returns 402 and starts no work; other routes are `false` or free GETs |

From the discovery page:

| Requirement | Status |
|---|---|
| `GET /openapi.json`, OpenAPI 3.1 | Met |
| `x-payment-info` with `offers[]` (amount as a base-unit string or null, currency, description, intent, method) on each paid operation | Met on `POST /v1/answers` and `POST /v1/benchmarks`; checked in the tests with pympp's `mpp.discovery.validate` (no errors, no warnings) |
| A `402` response on each paid operation | Met |
| Request body and output schemas (warnings when missing) | Met |
| `x-service-info` with categories and docs | Met |
| Served with caching | Met (60 seconds) |
| `npx mppx discover validate <url>` | Not run: needs a public URL |
| Registration on MPPScan (optional) | Not done |

## Before submitting

1. Deploy `WorkSettlement` on Tempo mainnet (chain 4217). Today it is on testnet only
   (42431, proxy `0x109dfe04AADf891C3F3445C5395B5577c0b58aAd`).
2. Deploy the service on a public https host (`../../deploy/`), fill in `serviceUrl`, `realm`,
   `docs.apiReference` and `owners`.
3. Make one real purchase of each product with a stock client (`mppx` and pympp), and one that ends in a
   refund owed. Nothing here has been verified with a real payment.
4. Replace the price hint with numbers read from the live `/openapi.json`, then run the three `pnpm` checks in
   a checkout of the directory repository.
