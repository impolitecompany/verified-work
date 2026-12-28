# Single-generator delivery candidate

This is an unaudited implementation for review and local tests. No existing proxy, provider endpoint or production billing path uses it.

## How one step works

1. The sponsor funds a finite supplier budget with an exact-transfer asset. Each run has one reservation slot. The limit cannot grow, and a closed run cannot reopen. A separate hosted ledger must limit retail spend, fees, retries, handoffs and other costs. Never count funds in two settlement systems.
2. The operator freezes the private request, buyer restrictions, state revision, delivery policy, quote expiry and deadlines. Use fresh opaque run and job identifiers, randomize commitments to sensitive material and keep plaintext off chain. Bind the account and retail limits in the frozen specification. The supplier signs a per-job delivery bid. No model call is required to bid.
3. The adapter authenticates the endpoint, operator, permitted readers, evidence source and deployment. Pass only normalized data to `vw_client.delivery.select`. The cost score is estimated variable cost divided by the conservative independently usable and billable share. Eligibility, deadline, exposure and contribution are gates. With fewer than two eligible operators this adapter returns no dispatchable choice. Separate direct purchase would require an explicit policy. The adapter fails the batch on an invalid signature. Keep malformed submissions out of the verified set.
4. Under a durable account lock, reserve customer and supplier exposure and bind the logical request to a single settlement path. After the sponsor's reservation is final, match the chain, escrow, run, job, bid digest, seller, price, deadline and active state. Check time and permissions again before releasing the prompt to the winner. A price change needs a fresh signed offer. Do not prepare losers. Never automatically repeat a dispatch whose outcome is unknown.
5. The provider signs a randomized result commitment. The checker independently obtains the result and verifies the specified delivery rules. An approval credits the winning provider its bid exactly once. It can withdraw accumulated earnings. A buyer refund, later edit or bad subjective rating does not claw back conforming work. Record quality independently and incorporate it into future eligibility.
6. The provider can submit evidence without waiting for the checker. With no evidence by the delivery deadline anyone can release the hold after that deadline. With timely evidence the checker can approve through the end of the following 24 hours. The independent reviewer can approve over the next 48 hours. After that, anyone can release unpaid funds. Store evidence and decision reasons privately. Reconcile late, missing or disputed outcomes before any replacement. A normal signed approval and delivery can be submitted together.

## Trust and limits

The sponsor chooses which bid to reserve. The contract cannot tell whether the best bid won, whether operators are independent or whether prose is accurate. A dishonest checker can approve a bad result. An unavailable checker and reviewer can leave conforming work unpaid. Require an agreed dispute process, monitored deadlines and a supplier make-good policy before real use. One blocked step can occupy a run for the entire review period. Benchmark this interruption cost and the two successful-path transactions against fixed supply. The initial design assumes the sponsor bears gas and overhead. There is no protocol fee on top of the bid.

Roles and asset are immutable. Use distinct authorized parties with tested key custody. Only ordinary exact-transfer, non-rebasing assets are supported. Token freezes or recipient restrictions can block withdrawals. Direct transfers outside fund are uncredited. The escrow is isolated from WorkSettlement, has no upgrade path and cannot cancel an active reservation at the sponsor's discretion. The EIP-712 domain is ImpoliteDelivery version 1 on the selected chain and contract. Both signatures and approvals bind the full winning bid through its digest. The contract supports ERC-1271. The Python adapter currently verifies canonical 65-byte EOA signatures only.

## Reproduce from contracts

Use the repository Foundry configuration, the client market dependencies, and cached proof dependencies for the offline Halmos command.

```sh
forge test --offline --match-contract DeliveryTest --fuzz-runs 1024
bash assurance/prove_delivery.sh
PYTHONPATH=../client/src python3 assurance/replay_delivery.py
```

The replay starts a disposable loopback Anvil node with synthetic offers, a scripted coworker result, mock funds and ephemeral local signers. It checks one generation, correct provider credit and return of unused funds. Gas on this node is not a Tempo price quote.

The Halmos harness checks reserve feasibility, conservation across up to two awards including a duplicate attempt, and refusal by modeled contract signers. It assumes ERC-1271 approval decisions and a mock asset. Timing, issuer behavior, arbitrary call sequences, off-chain recovery and quality are outside those proofs. Independent audit, provider agreements, authenticated integration, measured quality and costs, and a deployment-specific rehearsal are outstanding.
