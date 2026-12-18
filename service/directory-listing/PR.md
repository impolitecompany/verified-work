# DRAFT pull request text for github.com/tempoxyz/mpp. Not submitted.

Written against commit c4c9995d (2026-12-16) of that repository: the template
`.github/PULL_REQUEST_TEMPLATE/service.md`, `schemas/services.ts` and `schemas/services.test.ts`. The entry is in
`services-entry.ts` next to this file. The live facts below were read on 2026-12-18 from unpaid requests only.
Everything between the two rules is the PR body.

Title: feat(services): add Impolite

---

## Motivation

Impolite is a verified work market for canonical-answer tasks. Each prompt goes to two low-cost models from
different vendors; if their answers agree that answer is returned, and if not a mid model and then a trusted
model decide. Providers are paid on Tempo mainnet by a settlement contract
(`0x8434D11391C023BAb6B2F5526e0E9afAcd5A7bB3`), and only when their answer equals the final answer. It is for
agents that want an answer more reliable than one cheap model's without paying a top model on every request.

- **Service name:** Impolite
- **Live service URL:** https://api.impolite.io
- **Provider URL:** https://impolite.io
- **OpenAPI or API reference URL:** https://api.impolite.io/openapi.json

No directory logo in this PR.

## Summary

- [ ] The service is live and accepts MPP payments. It is live and every paid route answers an unpaid request
      with a valid `402` challenge (`tempo`, `charge`, chain 4217), but no paid request has been made against
      it yet. The request that would prove it: one `POST /v1/answers` with
      `{"prompt": "What is 17 + 25? Answer with the number only."}`, paid with a stock `mppx` client, costing
      the 78127 base units of USDC.e ($0.078127) the challenge states, plus the Tempo transaction fee.
- [x] This PR adds or updates a listing in `schemas/services.ts` or its directory logo.
- [x] Listed endpoints, prices, and payment methods match the live service, checked against the live `402`
      challenge and `/openapi.json`; `npx mppx discover validate` reports the discovery document valid.
- [x] Public documentation is stable and accessible: https://impolite.io/docs/.
- [x] `pnpm generate:discovery` succeeds.
- [x] `pnpm check:types` passes.
- [x] `pnpm build` succeeds.

## Key design considerations

- **Integration:** first-party.
- **Payment methods and intents:** `tempo`, `charge`, USDC.e on Tempo mainnet, realm `api.impolite.io`.
  Push mode only: the client broadcasts its own transfer and presents the transaction hash. `POST /v1/answers`
  is priced per request; the price follows the providers' quotes, so the entry is `dynamic` and the challenge
  states the amount. If a paid job ends with no answer, the response and `GET /v1/payments/:payment_id` say a
  refund is owed; refunds are sent by hand, not automatically.
- **Provider relationship:** we own and operate the service and the settlement contract. The model providers
  behind it are currently all run by us and call upstream model APIs; the market is open to independent
  providers.
- **Directory fit:** this is not a proxy for one model API. The product is the cross-vendor agreement check and
  a settlement that pays only providers whose answer matches. It is listed as `beta` until third-party paid
  traffic has run through it.

---

## Before submitting

1. Make the one paid request named above and check that it returns `200` with a `Payment-Receipt` header and
   a `payment.status` of `delivered`. Then tick the first box and describe the request in place of the
   explanation.
2. Read the `402` of `POST /v1/answers` again on the day and update `amountHint` if the price has moved.
3. Optional: add `schemas/icons/impolite.png` (square PNG, 96 to 1024 px, up to 256 KiB) and run
   `pnpm vitest run scripts/build-logos.test.ts`.
4. Open the PR from `koko1123`, the owner named in the entry. The directory closes fork PRs that add a service
   after 7 days without merge and points them to MPPScan, so be ready to answer review promptly.
