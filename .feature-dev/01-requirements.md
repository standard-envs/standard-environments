# Requirements: CheaperInference BYOK through LiteLLM

## Problem Statement

CheaperInference is currently available only through the operator-funded platform
gateway. A user cannot select CheaperInference in Stored Credentials, provide their
own API key, or have that key fund model calls across the Harbor harness roster.

## Acceptance Criteria

- [x] Stored Credentials offers CheaperInference API keys to every authenticated user when the server-side BYOK switch is enabled.
- [x] Registration validates the key without exposing it and stores only an opaque secret reference.
- [x] Model discovery is scoped to the selected user's runnable CheaperInference credential.
- [x] A user can select a discovered `cheaperinference/<model>` for every model-using harness with a retained LiteLLM delivery proof.
- [x] The raw user key reaches LiteLLM only during per-run route preparation and never enters the harness environment, job rows, logs, or API responses.
- [x] Each run is isolated from every other user's upstream credential and model deployment.
- [x] Virtual keys, transient LiteLLM model registrations, and GE secret material are cleaned up idempotently after success, failure, cancellation, or retry.
- [x] Existing operator-funded CheaperInference routing remains available as a distinct Platform route.
- [x] Direct OpenRouter, native subscription, self-hosted, judge, retry, metering, and artifact-scrubbing behavior does not regress.

## Scope

### In Scope

- API-key credentials only.
- CheaperInference text/chat models accepted by the reviewed provider catalog.
- Credential settings UI, live probe, catalog discovery, launch admission, LiteLLM route lifecycle, cleanup, metering provenance, and tests.
- All model-using harnesses for which the retained registry proves a LiteLLM delivery channel.

### Out of Scope

- OAuth or subscription credentials for CheaperInference.
- Non-chat modalities and models filtered out by the catalog contract.
- Pretending `nop`, credentialless agents, or gateway-unproven harnesses can make model calls.
- Automated reconciliation against CheaperInference's settled usage API.

## Technical Constraints

- Reuse the existing WorkOS identity, credential vault, SecretStore, and LiteLLM gateway.
- Never place plaintext credentials in PostgreSQL job/application tables or frontend state after submission.
- Do not share one LiteLLM model deployment across users' credentials.
- Route through a per-run virtual key and a per-run upstream model registration with deterministic cleanup.
- Preserve the provider registry as the single source of truth rather than adding UI-only special cases.
- Keep `main` read-only; implement in the managed worktree.
- Default the server-side BYOK switch off until the LiteLLM GW-05 recovery gate is proven live.

## Dependencies

- Credential provider enum, validation, probes, and settings schemas.
- Provider/model catalog registry and CheaperInference HTTP catalog normalization.
- Agent roster and model picker route metadata.
- Durable gateway intent, worker credential resolution, LiteLLM control-plane adapter, and cleanup sweeper.
- API, core, worker, web contracts, migrations if durable route metadata expands, and OKF documentation.

## Methodology: tdd

## Complexity: complex
