// DRAFT. Not submitted. Entry for `schemas/services.ts` in github.com/tempoxyz/mpp, appended after the last
// entry. Written and checked against commit c4c9995d (2026-12-16): `pnpm generate:discovery`, `pnpm check:types`,
// `pnpm build` and `pnpm vitest run schemas/` pass with it. Prices, currency, realm and recipient were read
// from the live 402 challenge of POST https://api.impolite.io/v1/answers on 2026-12-18. `TEMPO_PAYMENT` is
// USDC.e on Tempo mainnet (0x20c0...b9537d11c60e8b50), the currency that challenge names.

  // ── Impolite ─────────────────────────────────────────────────────────
  {
    id: "impolite",
    name: "Impolite",
    owners: [{ id: 7771746, login: "koko1123" }],
    url: "https://impolite.io",
    serviceUrl: "https://api.impolite.io",
    description:
      "A verified work market for canonical-answer tasks. Two low-cost models from different vendors answer each prompt; if they agree, that answer is returned, and if not a mid model and then a trusted model decide. Providers are paid on Tempo mainnet by a settlement contract, only when their answer equals the final one.",
    categories: ["ai"],
    integration: "first-party",
    tags: ["llm", "verification", "consensus", "agreement"],
    status: "beta",
    docs: {
      homepage: "https://impolite.io/docs/",
      apiReference: "https://api.impolite.io/openapi.json",
    },
    provider: { name: "Impolite", url: "https://impolite.io" },
    realm: "api.impolite.io",
    intent: "charge",
    payments: [TEMPO_PAYMENT],
    endpoints: [
      {
        healthCheck: {
          body: { prompt: "What is 17 + 25? Answer with the number only." },
        },
        route: "POST /v1/answers",
        desc: "One verified answer to a prompt. Optional task_class (default, arith, string, trace). A job that runs past the wait limit returns 202 with a poll_url.",
        dynamic: true,
        amountHint:
          "$0.078127 per answer at current provider quotes; the 402 challenge states the price",
        unitType: "request",
      },
      {
        healthCheck: false,
        route: "GET /v1/answers/:answer_id",
        desc: "Free. Result of an answer that returned 202",
      },
      {
        healthCheck: false,
        route: "GET /v1/payments/:payment_id",
        desc: "Free. What an MPP payment bought, and any refund owed or sent",
      },
      {
        route: "GET /v1/info",
        desc: "Free. Chain, settlement contract, token, task classes, limits and current MPP prices",
      },
      {
        route: "GET /v1/stats",
        desc: "Free. Jobs settled, share agreed and value settled over 24 hours, 7 days and all time",
      },
    ],
  },
