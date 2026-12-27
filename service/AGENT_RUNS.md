# Capped prepaid steps for agents

Use this endpoint for bounded decisions inside a longer workflow. The application owns the transcript, tool permissions and actions. Every step uses the existing two-provider checked market and the configured price for that job. Each turn can choose a different eligible pair. There is no guaranteed cache hit, fixed provider, accuracy guarantee or exemption from prompt limits.

## Example

An internal support assistant can decide whether to draft a reply, request a missing detail or ask for human review. Keep the draft separate from permission to send it. Persist a random run ID, a distinct wallet-wide step key, the exact request and its application state revision before dispatch. Load those values on recovery.

```python
from vw_client import Impolite

def classify(api_key, base_url, run_id, step_key, prompt):
    client = Impolite(api_key, base_url)
    result = client.agent_step(
        prompt,
        run_id=run_id,
        idempotency_key=step_key,
        limit_micro=30_000,
        max_step_micro=3_000,
        checks={"one_of": ["draft", "request_detail", "review"]},
    )
    return result, client.agent_status(run_id)
```

The example allows $0.03 for this run and $0.003 per step. A higher per-job price is refused. These are example limits. Checks supply evidence and do not change payment. Validate the answer and recheck state before acting. Apply the same provider restrictions to every request using `providers`. Privacy restrictions cover judges. The app can use `vw_client.agent_context.pack_context` with its own tokenizer, revision, required facts and character bound. It removes only whole optional turns and fails if mandatory context cannot fit.

## Accounting and recovery

- Send an API key and `Idempotency-Key` to `POST /v1/agent-answers`. A run ID is 1–96 ASCII letters, digits, underscores or hyphens. Use opaque IDs because the status path can appear in access logs. Keep keys and spending decisions in the application, outside model control.
- The first admitted step fixes the wallet's limit for that ID. Only one step can be pending per run. `GET /v1/agent-runs/{run_id}` returns the ceiling, gross spend, pending hold, remaining room in micro-USD and a pause flag. An unresolved answer releases its hold. Later refunds do not increase the run limit. Other run IDs, other endpoints, external tools and supplier costs are outside this cap. On-chain settlement stays per job.
- Poll a 202 at the returned URL. Retry transport failures with the identical body and key. The standard answer cache expires. The new ledger keeps hashed run and step identifiers, billing state, job IDs, task class and previous provider addresses without transcripts. An expired step cannot be bought again with its original key. A step that ends in an error the service names, such as `no_provider_pair`, costs nothing, leaves the run open and frees its key: send the identical request again after a wait.
- A run pauses only when a step is interrupted: its worker stopped, or it failed in a way the service did not foresee. The hold is given back once the step is ended. Check the run's balance and the application's own state, then lift the pause with `POST /v1/agent-runs/{run_id}/resume` (`agent_resume` in the Python client), which needs a key of the same wallet, is refused while a step is pending and changes neither the limit nor the spend. The interrupted step's key stays closed, so a replacement needs a new one. Leave that decision to the application's owner or its own recovery rules, not to the model.
- After an uncertain write (`run_uncertain`) send the identical request with the same key first: it returns the stored result if there is one, and `202` until the interrupted step has been ended, about two and a half minutes. Do not issue a new key for a closed step without checking whether its result was used.
- The agreement selector estimates both preparation bids plus expected judge cost. Where evidence is equally sparse it prefers continuity within the existing 5% band. For trained pairs continuity breaks equal cost scores. Eligibility, exploration and budget checks still apply. The score estimates work and cannot establish realized savings.

## Release and rollback

Start with `VW_AGENT_RUNS` disabled. Deploy the additive tables and worker logic everywhere, wait for old workers to drain, then enable `VW_AGENT_RUNS=1` in the custodial market with per-job billing. Verify authenticated polling, limits and stale-worker recovery against the release database before admitting users. Monitor held amounts, paused runs, retries, settlement failures and actual cost per accepted result. Disable the flag to stop new admissions. Leave current workers and tables in place for polling, reconciliation and recovery. Drain and reconcile all holds before reverting binaries. Never drop run history during a rollback.
