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

- [x] The service is live and accepts MPP payments. On 2026-12-18 a stock `mppx` 0.23.5 client paid
      `POST /v1/answers` with `{"prompt": "What is 17 + 25? Answer with the number only."}`: it escrowed
      24019 base units of USDC.e (transaction `0x5659d0b52b435ca8abe31539a5d375d047b66ccdebdb8c7478a1e571d71b84b7`),
      got `200` with a `Payment-Receipt` and the answer `42` (agreed by the two low-cost models), the job cost
      1691 units, and 22160 units came back automatically 13 seconds later
      (`0x992223406ac0da62cb5864a1d9b7a95c5f24120b46af0fa1d17bc14a26e72865`). Net price: $0.00186.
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
  Push mode only: the client broadcasts its own transfer and presents the transaction hash.
- **Pricing:** market price, no margin. A `charge` is paid before the job runs, so the `402` of
  `POST /v1/answers` names an escrow: the most the job can cost at the providers' current bids (every rung of
  the ladder, the settlement contract's percentage and flat fee). The buyer is charged what the job actually
  cost (the bids of the providers the contract paid, their fees and the flat fee); an agreed job pays only the
  two low-cost providers. The rest is sent back automatically to the paying address in one USDC.e transfer, less
  that transfer's network fee; the answer's `payment` object and `GET /v1/payments/:payment_id` show the cost
  breakdown, what was kept and the refund's transaction hash. A job that ends with no answer is refunded in
  full, less that fee. The escrow follows the bids, so the entry is `dynamic` and the challenge states it.
- **Provider relationship:** we own and operate the service and the settlement contract. The model providers
  behind it are currently all run by us and call upstream model APIs. Independent providers can register,
  but until the provider's own evidence posting is hardened we do not recommend running one for income.
- **Directory fit:** this is not a proxy for one model API. The product is the cross-vendor agreement check and
  a settlement that pays only providers whose answer matches. It is listed as `beta` until third-party paid
  traffic has run through it.

---

## Before submitting

1. Read the `402` of `POST /v1/answers` again on the day and update `amountHint` if the bids have moved.
2. Optional: add `schemas/icons/impolite.png` (square PNG, 96 to 1024 px, up to 256 KiB) and run
   `pnpm vitest run scripts/build-logos.test.ts`.
3. Open the PR from `koko1123`, the owner named in the entry. The directory closes fork PRs that add a service
   after 7 days without merge and points them to MPPScan, so be ready to answer review promptly.
