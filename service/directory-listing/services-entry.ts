// DRAFT. Not submitted. Entry for `schemas/services.ts` in github.com/tempoxyz/mpp, written against the
// `ServiceDef` and `EndpointDef` types as they were in that file at commit b5ee8cd.
//
// Before this can be submitted (see PR.md): the service must be live on Tempo mainnet and the placeholders
// marked TODO must be filled in. The amounts below must be read again from the live `/openapi.json`.

  // ── Verified Work ─────────────────────────────────────────
  {
    id: "verified-work",
    name: "Verified Work",
    owners: [{ id: 0 /* TODO: gh api users/<login> --jq .id */, login: "TODO" }],
    url: "https://github.com/impolitecompany/verified-work",
    serviceUrl: "https://TODO.example", // TODO: the public host of the service
    description:
      "Answers checked by agreement. Two low-cost models answer independently behind a commit and reveal; if they agree the job is done, and if they disagree a stronger model decides. A settlement contract on Tempo pays each model provider only when its answer equals the final answer. Also sells a fixed-price benchmark of that method on your own examples.",
    categories: ["ai"],
    integration: "first-party",
    tags: ["llm", "verification", "agreement", "benchmark", "chat"],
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
    realm: "TODO.example", // TODO: must equal VW_MPP_REALM on the live service
    intent: "charge",
    payments: [{ method: "tempo", currency: ousd(4217).address, decimals: 6 }],
    endpoints: [
      {
        route: "POST /v1/answers",
        desc: "One verified answer to a prompt. One charge per request; the answer comes back with a Payment-Receipt and a receipt id. If the job ends with no answer the full amount is owed back and the response says so.",
        dynamic: true,
        amountHint:
          "TODO: read from the live /openapi.json. The most the job can cost at the providers' current quotes plus a 10% margin, fixed per request before the job runs",
        unitType: "request",
        // An unpaid POST answers 402 and starts no work, so it is safe to repeat.
        healthCheck: { body: { prompt: "What is 17 + 25? Answer with the number only." } },
      },
      {
        route: "POST /v1/benchmarks",
        desc: "A benchmark of agreement-checked answers against single models on up to 100 of your own examples, with three reports. Returns an access token for the result.",
        amount: "49000000", // TODO: must equal VW_BENCHMARK_PRICE_USD on the live service
        unitType: "request",
        healthCheck: false, // the body is a full benchmark request
      },
      {
        route: "GET /v1/benchmarks/{id}",
        desc: "Free. Status and reports of a benchmark, with the access token returned at purchase",
        healthCheck: false,
      },
      {
        route: "GET /v1/payments/{payment_id}",
        desc: "Free. What an MPP payment bought, and whether a refund is owed or was sent",
        healthCheck: false,
      },
      {
        route: "GET /v1/stats",
        desc: "Free. Jobs settled, share agreed, upstream MPP payments, providers paid and value settled, for 24 hours, 7 days and all time, with the operator's own traffic reported apart",
      },
      {
        route: "GET /v1/info",
        desc: "Free. Chain, settlement contract, token, fee, task classes, limits and current MPP prices",
      },
    ],
  },
