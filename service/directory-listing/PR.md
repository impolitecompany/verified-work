# DRAFT pull request text for github.com/tempoxyz/mpp. Not submitted.

Title: Add Verified Work to the service directory

## What the service is

Verified Work sells answers that have been checked by agreement. A request goes to two low-cost models from
different vendors, each behind a commit and reveal so neither can copy the other. If their answers are equal
the job is done. If not, a mid-priced model answers, and only if it matches neither does a top model decide.
Settlement is a contract on Tempo (`WorkSettlement`): the caller funds a Tempo payment channel whose payee is
the contract, and the contract pays each model provider only when its answer equals the final answer. A job
that ends with no answer charges nothing.

The model providers behind the service buy their own answers from services in this directory over MPP, so
each job is also a set of ordinary MPP payments on Tempo. `GET /v1/stats` reports those publicly, with the
operator's own traffic separated from customer traffic.

## Checklist from the submission guide

- [ ] The service is live and accepting payments via MPP. NOT YET: see "Before submitting".
- [ ] Entry added to `schemas/services.ts` (draft in `services-entry.ts` next to this file).
- [ ] `pnpm generate:discovery` succeeds. Not run: this draft was never applied to a checkout of the repository.
- [ ] `GET /openapi.json` on the service carries `x-service-info` and, on `POST /v1/answers`,
      `x-payment-info`. Implemented and tested in `service/tests/test_market_api.py`.
- [ ] Registered on MPPScan. Not done.

## Before submitting

1. Deploy the service on a public https host and fill in `serviceUrl`, `docs.apiReference` and `owners`.
2. `WorkSettlement` must be deployed on Tempo mainnet (chain 4217). Today it is on testnet only
   (42431, proxy `0x109dfe04AADf891C3F3445C5395B5577c0b58aAd`).
3. The inbound path must be payable by a stock MPP client. Today an unpaid `POST /v1/answers` answers 402
   with a `WWW-Authenticate: Payment` challenge (method `tempo`, intent `session`, recipient = the contract),
   but the request is then paid with caller-signed job authorizations in the request body, not with an
   `Authorization: Payment` credential. A stock client that opens a session to the contract and sends a
   voucher credential is not served yet. Either build that adapter or the directory reviewers will,
   correctly, not count the service as "accepting payments via MPP".
4. Replace the price hint with numbers measured on mainnet.
