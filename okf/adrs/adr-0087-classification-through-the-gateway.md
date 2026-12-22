---
type: adr
title: "ADR-0087: Dataset classification can call Jev through our gateway"
description: "The front door serves LiteLLM's decisions route after /k/<saved key name>, and two settings send the dataset worker's and the application backfill's paid classifier calls there on an SE key."
resource: "packages/ge-core/src/ge_core/adapters/openrouter_taxonomy.py"
tags: [adr, gateway, taxonomy, se-keys, openrouter]
status: stable
timestamp: "2026-12-22"
sources:
  - "services/gateway-runtime/src/ge_gateway_runtime/main.py"
  - "packages/ge-core/src/ge_core/adapters/openrouter_taxonomy.py"
  - "services/api/src/ge_api/settings.py"
  - "services/api/src/ge_api/services/controlled_taxonomy_rollout.py"
  - "services/api/src/ge_api/services/application_taxonomy_rollout.py"
  - "services/orchestrator/src/ge_orchestrator/dataset_activities.py"
related:
  - "okf/adrs/adr-0007-platform-gateway-on-cloud-run.md"
  - "okf/adrs/adr-0013-self-service-api-keys.md"
  - "okf/architectures/platform-gateway.md"
  - "okf/datasets/dataset-taxonomy-publication.md"
---

# ADR-0087: Dataset classification can call Jev through our gateway

## Status

Accepted on 2026-12-22. The owner asked for it the same day: model calls go through our
gateway, on the saved key `main_open_router`.

## Context

Every dataset publish asks OpenRouter's Jev to classify its tasks. The dataset worker
called OpenRouter directly on a key that nothing else used. On 2026-12-22 that key had no
credit left, so every publish stopped with `taxonomy_provider_credits_exhausted`, while
the owner's saved OpenRouter key had credit.

The gateway could not take the call. Jev is a decisions model, and OpenRouter answers 400
when it is asked on the chat route. Our front door had no decisions route, so every other
address answered 404.

## Decision

1. **One new address.** The front door serves
   `POST /k/<saved key name>/v1/systemone`. This is a route LiteLLM 1.109.0 already has.
   It takes the classifier's request as it is, runs the hook that puts in the saved key,
   and calls the same OpenRouter address the worker called directly. The LiteLLM config
   and the callbacks do not change.
2. **Only after `/k/`.** Without a saved key name the route answers 404. It needs an SE
   key, like every named address, so the key a job runs on gains no new route.
3. **Two settings choose the way.** `GE_API_TAXONOMY_GATEWAY_URL` is the named address,
   such as `https://gateway.standardenvs.com/k/main_open_router`, and
   `GE_API_TAXONOMY_GATEWAY_KEY` is an SE key of that saved key's owner. With both set,
   calls go through the gateway. With neither, they go to OpenRouter as before, which is
   the default. With one, no call is made and the error names the missing setting.
4. **The SE key has a setting of its own.** The backfill's `provider` mode sends
   `GE_API_TAXONOMY_OPENROUTER_API_KEY` to OpenRouter to read its balance. An SE key in
   that setting would be handed to OpenRouter.
5. **Who uses it.** The dataset worker, for Jev and for the paid chat fallback (off by
   default), and the controlled backfill's `application` mode. The `provider` mode stays
   on the raw key, because its budget is that key's own balance at OpenRouter.

## Alternatives

- **LiteLLM's `/v1/decisions`.** It takes OpenAI's format and answered our request with
  400.
- **A LiteLLM pass-through endpoint.** It would add config for a route LiteLLM already
  has.
- **Credit on the old key.** Classification would stay outside the gateway and its call
  records.

## Consequences

- Each call is kept in the SE key owner's call records with its tokens and cost, while
  recording is on. The classifier sends no session, so each call is a run of its own in
  the key's Runs list.
- LiteLLM sends a call that OpenRouter answers with 429 or 500 three times, and drops
  `Retry-After`. The worker's four attempts can therefore reach OpenRouter 12 times. A 402
  for spent credit is sent once.
- LiteLLM refuses a `choice` answer without `confidence`. OpenRouter's reference calls
  that field optional; the live answers its docs show carry it.
- On the chat fallback LiteLLM returns the model name that was asked for, so the check
  that the right model answered cannot fail there. Jev answers keep OpenRouter's own name.
- LiteLLM drops a reasoning level named in the address on this route.
- An application budget ledger is tied to the key it was opened with, so moving to the
  gateway needs a new ledger.
- The front door's image must be rebuilt and pinned with this change, or the address
  answers 404 in production.

The request, answer, cost, retry, 402, level and refusal claims come from a local LiteLLM
1.109.0 with this repository's config, hooks, front door and classifiers in front of a
fake OpenRouter on 2026-12-22. No call to the real OpenRouter was made for it.
