// DRAFT. Not submitted. Entry for `schemas/services.ts` in github.com/tempoxyz/mpp, written against the
// `ServiceDef` type as it was in that file on 2026-12-15.
//
// Before this can be submitted (see PR.md): the service must be live on Tempo mainnet, the placeholders
// marked TODO must be filled in, and the inbound payment path must be one a stock MPP client can complete.

  // ── Verified Work ─────────────────────────────────────────
  {
    id: "verified-work",
    name: "Verified Work",
    owners: [{ id: 0 /* TODO: gh api users/<login> --jq .id */, login: "TODO" }],
    url: "https://github.com/impolitecompany/verified-work",
    serviceUrl: "https://TODO.example", // TODO: the public host of the service
    description:
      "Answers checked by agreement. Two low-cost models answer independently behind a commit and reveal; if they agree you pay only those two, and if they disagree a stronger model decides. A settlement contract on Tempo pays each model provider only when its answer equals the final answer, and charges nothing when a job ends with no answer.",
    categories: ["ai"],
    integration: "first-party",
    tags: ["llm", "verification", "agreement", "pay-on-agreement", "chat", "ai"],
    status: "beta",
    docs: {
      homepage: "https://github.com/impolitecompany/verified-work",
      llmsTxt:
        "https://github.com/impolitecompany/verified-work/blob/main/service/README.md",
      apiReference: "https://TODO.example/openapi.json",
    },
    provider: {
      name: "Impolite Company",
      url: "https://github.com/impolitecompany",
    },
    realm: "verified-work",
    intent: "session",
    payments: [{ method: "tempo", currency: ousd(4217).address, decimals: 6 }],
    endpoints: [
      {
        route: "POST /v1/answers",
        desc: "One verified answer. Paid from a Tempo channel whose payee is the WorkSettlement contract; the contract charges per job, only for answers that match the final answer.",
        dynamic: true,
        amountHint:
          "Follows the providers' signed quotes; about $0.002 to $0.004 per answer on the measured task set, never above the max_price you send",
        unitType: "request",
        healthCheck: false,
      },
      {
        route: "POST /v1/jobs",
        desc: "Free. Returns the job authorizations (EIP-712 typed data) for a prompt, for the caller to check and sign",
        healthCheck: false,
      },
      {
        route: "GET /v1/stats",
        desc: "Free. Jobs settled, share agreed, upstream MPP payments, providers paid and value settled, for 24 hours, 7 days and all time, with the operator's own traffic reported apart",
      },
      {
        route: "GET /v1/info",
        desc: "Free. Chain, settlement contract, token, fee, task classes and limits",
      },
    ],
  },
